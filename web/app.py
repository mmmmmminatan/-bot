import json
import sqlite3
import math
import mimetypes
import os
import secrets
import select
import shutil
import time
import threading
from contextlib import contextmanager
from flask import g
from concurrent.futures import ThreadPoolExecutor
import zipfile
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from io import BytesIO
from functools import lru_cache
import re
from PIL import Image, ImageOps
from itsdangerous import URLSafeSerializer, BadSignature

from database import connect, get_cached_owo_balance, invalidate_owo_balance_cache, set_request_id
from flask import Flask, Response, jsonify, redirect, request, session, send_from_directory, send_file, stream_with_context

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# Web source files are stored in grouped ZIP archives in the repository.
# Extract them on startup so existing URLs and relative asset paths keep working.
def extract_web_bundles():
    for archive_name in ("sounds.zip", "all-game-icons.zip"):
        archive_path = os.path.join(BASE_DIR, archive_name)
        if not os.path.isfile(archive_path):
            continue
        with zipfile.ZipFile(archive_path) as archive:
            base = os.path.realpath(BASE_DIR)
            for member in archive.infolist():
                target = os.path.realpath(os.path.join(BASE_DIR, member.filename))
                if target != base and not target.startswith(base + os.sep):
                    raise RuntimeError(f"Unsafe path in {archive_name}: {member.filename}")
                # Keep the checked-in blackjack page as an override of the bundled copy.
                if os.path.basename(member.filename) == "blackjack_3d_table.html" and os.path.isfile(os.path.join(BASE_DIR, "blackjack_3d_table.html")):
                    continue
                archive.extract(member, BASE_DIR)

    # Older web images are bundled at web/images.zip. Extract them back into
    # the web root so Flask can serve the original /asset paths.
    web_image_archive = os.path.join(BASE_DIR, "images.zip")
    if os.path.isfile(web_image_archive):
        with zipfile.ZipFile(web_image_archive) as archive:
            base = os.path.realpath(BASE_DIR)
            for member in archive.infolist():
                target = os.path.realpath(os.path.join(BASE_DIR, member.filename))
                if target != base and not target.startswith(base + os.sep):
                    raise RuntimeError(f"Unsafe path in web/images.zip: {member.filename}")
            archive.extractall(BASE_DIR)

    # New repository-wide images are packed in the root-level images.zip.
    project_root = os.path.dirname(BASE_DIR)
    image_archive = os.path.join(project_root, "images.zip")
    if os.path.isfile(image_archive):
        with zipfile.ZipFile(image_archive) as archive:
            base = os.path.realpath(project_root)
            for member in archive.infolist():
                target = os.path.realpath(os.path.join(project_root, member.filename))
                if target != base and not target.startswith(base + os.sep):
                    raise RuntimeError(f"Unsafe path in images.zip: {member.filename}")
            archive.extractall(project_root)

extract_web_bundles()

# Convert every uploaded lobby icon at startup. There is deliberately no
# four-file or twelve-file cap; new uploads are picked up on the next deploy.
def sync_uploaded_game_icons():
    source_dir = os.path.join(BASE_DIR, "game-icon-uploads")
    output_dir = os.path.join(BASE_DIR, "game-icons", "uploaded")
    os.makedirs(output_dir, exist_ok=True)
    supported = {".png", ".jpg", ".jpeg", ".bmp", ".tif", ".tiff"}
    for filename in sorted(os.listdir(source_dir)) if os.path.isdir(source_dir) else []:
        source_path = os.path.join(source_dir, filename)
        if not os.path.isfile(source_path) or os.path.splitext(filename)[1].lower() not in supported:
            continue
        output_path = os.path.join(output_dir, os.path.splitext(filename)[0] + ".webp")
        try:
            # Do not re-encode every uploaded icon on every worker restart.
            if (os.path.isfile(output_path)
                    and os.path.getmtime(output_path) >= os.path.getmtime(source_path)):
                continue
            with Image.open(source_path) as opened:
                image = ImageOps.exif_transpose(opened)
                if image.mode not in ("RGB", "RGBA"):
                    image = image.convert("RGBA" if "transparency" in image.info else "RGB")
                image.save(output_path, "WEBP", quality=88, method=6)
        except Exception:
            app.logger.exception("Could not convert uploaded game icon: %s", filename)


app = Flask(__name__, static_folder=BASE_DIR, static_url_path="")
sync_uploaded_game_icons()

@app.before_request
def assign_request_id():
    # Reuse a caller-provided id only when it is safe and bounded.
    supplied = request.headers.get("X-Request-ID", "")
    request_id = supplied[:80] if supplied and all(c.isalnum() or c in "-_." for c in supplied) else secrets.token_hex(8)
    g.request_id = request_id
    set_request_id(request_id)


# Optimize lobby/game icon responses without changing the source artwork.
# The cached WebP bytes avoid repeating image conversion on every request.
@lru_cache(maxsize=128)
def _optimized_game_icon(raw_bytes):
    with Image.open(BytesIO(raw_bytes)) as source:
        source.load()
        # Lobby tiles render at a small on-screen size, so cap their delivered
        # dimensions and quality to reduce mobile transfer size substantially.
        source.thumbnail((256, 256), Image.Resampling.LANCZOS)
        has_alpha = "A" in source.getbands() or "transparency" in source.info
        image = source.convert("RGBA" if has_alpha else "RGB")
        output = BytesIO()
        image.save(output, format="WEBP", quality=65, method=5)
        return output.getvalue()


@app.after_request
def optimize_game_icon_response(response):
    if (request.path.startswith("/game-icon/")
            and response.status_code == 200
            and response.mimetype in ("image/png", "image/jpeg", "image/webp")):
        try:
            optimized = _optimized_game_icon(response.get_data())
            response.set_data(optimized)
            response.mimetype = "image/webp"
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            response.headers["X-Content-Type-Options"] = "nosniff"
        except Exception:
            app.logger.exception("Game icon optimization failed; serving original image")
    return response

@app.after_request
def cache_static_game_assets(response):
    # The MBET home-screen icon is the only static asset that must never be
    # cached. This lets iOS/Safari revalidate the icon on every request while
    # preserving the existing long-lived cache policy for game assets.
    if request.path == "/mbet-home-icon.png":
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        return response

    # Keep game pages and API responses fresh, but cache their heavy static
    # dependencies so moving between games does not redownload every asset.
    if (response.status_code == 200
            and not request.path.startswith("/api/")
            and response.mimetype in {
                "image/png", "image/jpeg", "image/webp", "image/gif",
                "image/svg+xml", "audio/mpeg", "audio/ogg", "audio/wav",
                "video/mp4", "text/css", "application/javascript",
                "font/woff", "font/woff2", "application/font-woff",
            }):
        if request.args.get("v"):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        else:
            response.headers.setdefault("Cache-Control", "public, max-age=86400")
    return response

app.secret_key = os.environ.get("WEB_SESSION_SECRET", "")
DICE_CSRF_SERIALIZER = URLSafeSerializer(app.secret_key, salt="mbot-dice-csrf-v1")
app.config.update(
    MAX_CONTENT_LENGTH=64 * 1024 * 1024,
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "true").lower() == "true",
    PERMANENT_SESSION_LIFETIME=60 * 60 * 24 * 7,
)

DISCORD_CLIENT_ID = os.environ.get("DISCORD_CLIENT_ID", "")
DISCORD_CLIENT_SECRET = os.environ.get("DISCORD_CLIENT_SECRET", "")
DISCORD_REDIRECT_URI = os.environ.get("DISCORD_REDIRECT_URI", "")
DATABASE_URL = os.environ.get("TURSO_DATABASE_URL", "")

# Use the same Turso connection layer as the Discord bot.
@contextmanager
def db_connection(*args, **kwargs):
    # Forward local lock-wait timeout options to the shared Turso adapter.
    with connect(*args, **kwargs) as connection:
        yield connection

# Discord network logging must never hold a game response open.
_WEB_LOG_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="web-win-log")

def queue_web_win_log(user, game, bet, payout, currency="OWO"):
    try:
        _WEB_LOG_EXECUTOR.submit(send_web_game_win_log, dict(user or {}), game, int(bet), int(payout), currency)
    except Exception:
        app.logger.exception("Could not queue web win log")

def queue_th_final_win_log(user, profit, currency="OWO"):
    try:
        _WEB_LOG_EXECUTOR.submit(send_th_final_win_log, dict(user or {}), int(profit), currency)
    except Exception:
        app.logger.exception("Could not queue Treasure Hunt win log")

SCORE_DATA_KEY = os.environ.get("BALANCE_DATA_KEY", "balances.json")
OWNER_DISCORD_ID = os.environ.get("OWNER_DISCORD_ID", "")
PRESENCE_ACTIVE_SECONDS = 300

# MBET Discord server (guild) used for server-tag eligibility.
MBET_GUILD_ID = "1587937255257800836"

# Treasure Hunt sends a single winner log only after the round is finalized.
WIN_LOG_SETTING_KEY = "casino_win_log_channel_id"
# User-confirmed MBET win-log channels.
DEFAULT_WIN_LOG_CHANNEL_ID = 1579516084393082970
BIG_WIN_LOG_CHANNEL_ID = 1587945940319346860
BIG_WIN_PAYOUT_THRESHOLD = 5_000_000
DISCORD_BOT_TOKEN = os.environ.get("DISCORD_TOKEN", "")

def queue_plinko_integrity_alert(user, round_id, reason, bet=0, landed_pocket=None, server_pocket=None):
    """Queue owner notification for Plinko integrity errors."""
    try:
        _WEB_LOG_EXECUTOR.submit(send_plinko_integrity_alert, dict(user or {}), str(round_id or "unknown"), str(reason or "unknown"), int(bet or 0), landed_pocket, server_pocket)
    except Exception:
        app.logger.exception("Could not queue Plinko integrity alert")

def send_plinko_integrity_alert(user, round_id, reason, bet=0, landed_pocket=None, server_pocket=None):
    if not DISCORD_BOT_TOKEN or not OWNER_DISCORD_ID:
        app.logger.error("Plinko integrity alert unavailable: DISCORD_TOKEN or OWNER_DISCORD_ID missing")
        return
    try:
        headers = {"Authorization": f"Bot {DISCORD_BOT_TOKEN}", "Content-Type": "application/json", "User-Agent": "MBOT-Web/1.0"}
        dm_req = Request("https://discord.com/api/v10/users/@me/channels", data=json.dumps({"recipient_id": str(OWNER_DISCORD_ID)}).encode("utf-8"), headers=headers, method="POST")
        with urlopen(dm_req, timeout=8) as response:
            dm = json.loads(response.read().decode("utf-8"))
        channel_id = str(dm.get("id") or "")
        if not channel_id:
            raise RuntimeError("Discord did not return an owner DM channel")
        player_id = str(user.get("id") or "unknown")
        player_name = str(user.get("display_name") or user.get("username") or player_id)[:80]
        details = ["🚨 PLINKO 整合性エラー", f"理由: {reason[:300]}", f"ユーザー: {player_name} ({player_id})", f"Round ID: {round_id[:128]}", f"BET: {int(bet):,} OWO", f"画面のポケット: {landed_pocket if landed_pocket is not None else 'N/A'}", f"サーバーのポケット: {server_pocket if server_pocket is not None else 'N/A'}", "残高・ラウンド状態を確認してください。"]
        msg_req = Request(f"https://discord.com/api/v10/channels/{channel_id}/messages", data=json.dumps({"content": "\\n".join(details)}, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        with urlopen(msg_req, timeout=8) as response:
            response.read()
    except Exception:
        app.logger.exception("Could not deliver Plinko integrity alert")

def send_th_final_win_log(user, profit, currency="OWO"):
    profit = int(profit)
    if profit <= 0 or not DISCORD_BOT_TOKEN:
        return
    try:
        win_channel = DEFAULT_WIN_LOG_CHANNEL_ID
        channel_ids = [win_channel]
        if profit >= BIG_WIN_PAYOUT_THRESHOLD:
            channel_ids.append(BIG_WIN_LOG_CHANNEL_ID)
        headers = {
            "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "MBOT-Web/1.0",
        }
        for channel_id in dict.fromkeys(channel_ids):
            payload = {"embeds": [{
                "description": f"**TREASURE HUNT**　+{profit:,} {currency}",
                "color": 0x2ECC71,
                "author": {"name": str(user.get("display_name") or user.get("username") or user.get("id"))},
            }]}
            send = Request(
                f"https://discord.com/api/v10/channels/{channel_id}/messages",
                data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                headers=headers,
                method="POST",
            )
            with urlopen(send, timeout=8) as response:
                response.read()
    except Exception:
        app.logger.exception("TH final win log failed")

def send_web_game_win_log(user, game, bet, payout, currency="OWO"):
    """Send every positive-net web-game win to both Discord win-log channels."""
    profit = int(payout) - int(bet)
    if profit <= 0:
        return 0
    if not DISCORD_BOT_TOKEN or not DATABASE_URL:
        app.logger.error("Web game win log unavailable: Discord token or database URL missing")
        return 0
    sent = 0
    try:
        win_channel = DEFAULT_WIN_LOG_CHANNEL_ID
        channel_ids = [win_channel]
        if profit >= BIG_WIN_PAYOUT_THRESHOLD:
            channel_ids.append(BIG_WIN_LOG_CHANNEL_ID)
        headers = {
            "Authorization": f"Bot {DISCORD_BOT_TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "MBOT-Web/1.0",
        }
        player = str(user.get("display_name") or user.get("username") or user.get("id") or "Player")[:80]
        payload = {"embeds": [{
            "title": f"{str(game)[:80]} — WIN",
            "description": f"**BET**　{int(bet):,} {currency}\n**PAYOUT**　{int(payout):,} {currency}\n**NET**　+{profit:,} {currency}",
            "color": 0xF1C40F,
            "author": {"name": player},
        }]}
        for channel_id in channel_ids:
            try:
                check = Request(f"https://discord.com/api/v10/channels/{channel_id}", headers=headers)
                send = Request(
                    f"https://discord.com/api/v10/channels/{channel_id}/messages",
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers=headers,
                    method="POST",
                )
                with urlopen(send, timeout=8) as response:
                    response.read()
                sent += 1
            except Exception:
                app.logger.exception("Web game Discord win log failed: channel=%s", channel_id)
    except Exception:
        app.logger.exception("Web game Discord win log setup failed")
    return sent

def record_web_game_activity(cursor, user, game, currency, bet, win_amount, net_result):
    # WebのWIN FEEDとサーバータグ還元はOWOゲームのみ対象。
    if str(currency or "").upper() != "OWO":
        return
    user_id = str(user.get("id") or "")
    loss_amount = max(0, -int(net_result or 0))
    refund_amount = 0
    refund_rate = 0
    if (user_id and bool(user.get("server_tag_enabled"))
            and str(user.get("server_tag_guild_id") or "").strip() == MBET_GUILD_ID
            and loss_amount > 0):
        # Each settled game independently draws an integer rate from 1% to 10%.
        refund_rate = secrets.randbelow(10) + 1
        refund_amount = (loss_amount * refund_rate) // 100
        if refund_amount > 0:
            cursor.execute(
                "UPDATE web_owo_balances SET balance=balance+%s, updated_at=NOW() WHERE user_id=%s",
                (refund_amount, user_id),
            )
            app.logger.info(
                "SERVER_TAG_REFUND user_id=%s game=%s loss=%s rate=%s refund=%s",
                user_id, str(game)[:80], loss_amount, refund_rate, refund_amount,
            )
    cursor.execute("CREATE TABLE IF NOT EXISTS web_game_activity (activity_id BIGSERIAL PRIMARY KEY,user_id TEXT NOT NULL,display_name TEXT NOT NULL,game_name TEXT NOT NULL,currency TEXT NOT NULL,bet BIGINT NOT NULL DEFAULT 0,win_amount BIGINT NOT NULL DEFAULT 0,net_result BIGINT NOT NULL DEFAULT 0,created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())")
    cursor.execute("INSERT INTO web_game_activity (user_id,display_name,game_name,currency,bet,win_amount,net_result) VALUES (%s,%s,%s,%s,%s,%s,%s)", (user_id,str(user.get('display_name') or user.get('username') or 'Player')[:80],game,currency,max(0,int(bet)),max(0,int(win_amount)),int(net_result)))
    cursor.execute("NOTIFY mbot_win_feed, 'new'")

def ensure_presence_table():
    with db_connection(DATABASE_URL, connect_timeout=8) as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_presence (
                    visitor_id TEXT PRIMARY KEY, user_id TEXT, username TEXT,
                    display_name TEXT NOT NULL, avatar TEXT,
                    authenticated BOOLEAN NOT NULL DEFAULT FALSE,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    game_name TEXT NOT NULL DEFAULT 'ホーム'
                )
            """)
            cursor.execute("ALTER TABLE web_presence ADD COLUMN IF NOT EXISTS game_name TEXT NOT NULL DEFAULT 'ホーム'")
        connection.commit()

def is_owner():
    user = session.get("user") or {}
    # Discord IDs may arrive as integers or strings depending on the OAuth/session path.
    return bool(OWNER_DISCORD_ID and str(user.get("id") or "").strip() == str(OWNER_DISCORD_ID).strip())

def presence_visitor_id(user):
    if user:
        return "discord:" + str(user["id"])
    if "presence_id" not in session:
        session["presence_id"] = secrets.token_urlsafe(24)
    return "guest:" + session["presence_id"]


def configured():
    return all((app.secret_key, DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET,
                DISCORD_REDIRECT_URI, DATABASE_URL))


# Central maintenance control shared by every MBOT WEB game.
MAINTENANCE_SETTING_KEY = "web_game_maintenance_config"
GAME_MAINTENANCE = {
    "plinko": {"label": "プリンコ", "message": "プリンコはメンテナンス中です。"},
    "roulette": {"label": "ルーレット", "message": "ルーレットはメンテナンス中です。"},
    "poker": {"label": "ポーカー", "message": "ポーカーはメンテナンス中です。"},
    "blackjack": {"label": "ブラックジャック", "message": "ブラックジャックはメンテナンス中です。"},
    "highlow": {"label": "ハイ＆ロー", "message": "ハイ＆ローはメンテナンス中です。"},
    "coinflip": {"label": "コインフリップ", "message": "コインフリップはメンテナンス中です。"},
    "treasurehunt": {"label": "トレジャーハント", "message": "トレジャーハントはメンテナンス中です。"},
    "excavation": {"label": "発掘スロット", "message": "発掘スロットはメンテナンス中です。"},
    "chicken": {"label": "チキンロード", "message": "チキンロードはメンテナンス中です。"},
    "crash": {"label": "クラッシュ", "message": "クラッシュはメンテナンス中です。"},
    "royaljewelblast": {"label": "ロイヤルジュエルブラスト", "message": "ロイヤルジュエルブラストはメンテナンス中です。"},
    "crazytime": {"label": "CRAZY TIME", "message": "CRAZY TIMEはメンテナンス中です。"},
    "roulettecolors": {"label": "COLOR ROULETTE", "message": "COLOR ROULETTEはメンテナンス中です。"},
}
GAME_PAGE_PATHS = {
    "/crazy-time": "crazytime", "/crazy-time/": "crazytime", "/crazy-time.html": "crazytime",
    "/plinko": "plinko", "/plinko.html": "plinko",
    "/roulette": "roulette", "/roulette.html": "roulette",
    "/roulette-colors": "roulettecolors", "/roulette-colors/": "roulettecolors", "/roulette-colors.html": "roulettecolors",
    "/poker": "poker", "/poker.html": "poker",
    "/blackjack": "blackjack", "/blackjack.html": "blackjack",
    "/blackjack_3d_table.html": "blackjack", "/blackjack_tables.html": "blackjack",
    "/highlow": "highlow", "/highlow.html": "highlow",
    "/coinflip": "coinflip", "/coinflip.html": "coinflip",
    "/th": "treasurehunt", "/th.html": "treasurehunt",
    "/excavation": "excavation", "/excavation.html": "excavation",
    "/chicken": "chicken", "/chicken.html": "chicken",
    "/crash": "crash", "/crash.html": "crash",
    "/royal-jewel-blast": "royaljewelblast", "/royal-jewel-blast/": "royaljewelblast",
    "/royal-jewel-blast.html": "royaljewelblast",
}
GAME_API_PREFIXES = {
    "/api/crazy-time/": "crazytime",
    "/api/plinko/": "plinko", "/api/roulette/": "roulette",
    "/api/roulette-colors/": "roulettecolors",
    "/api/poker/": "poker",
    "/api/blackjack/": "blackjack", "/api/bj/": "blackjack",
    "/api/highlow/": "highlow", "/api/coinflip/": "coinflip",
    "/api/th/": "treasurehunt", "/api/treasurehunt/": "treasurehunt",
    "/api/excavation/": "excavation", "/api/chicken/": "chicken",
    "/api/crash/": "crash",
}


def maintenance_defaults():
    return {
        "enabled": False,
        "message": "全ゲームは一時的にメンテナンス中です。しばらくしてから再度お試しください。",
        "games": {
            key: {"enabled": False, "message": value["message"]}
            for key, value in GAME_MAINTENANCE.items()
        },
    }


def read_maintenance_config(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS mbot_app_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )
    """)
    cursor.execute("SELECT setting_value FROM mbot_app_settings WHERE setting_key=%s",
                   (MAINTENANCE_SETTING_KEY,))
    row = cursor.fetchone()
    config = maintenance_defaults()
    if row and row[0]:
        try:
            saved = json.loads(row[0])
            if isinstance(saved, dict):
                config["enabled"] = bool(saved.get("enabled", False))
                config["message"] = str(saved.get("message") or config["message"])[:240]
                saved_games = saved.get("games") if isinstance(saved.get("games"), dict) else {}
                for key in GAME_MAINTENANCE:
                    item = saved_games.get(key) if isinstance(saved_games.get(key), dict) else {}
                    config["games"][key]["enabled"] = bool(item.get("enabled", False))
                    config["games"][key]["message"] = str(
                        item.get("message") or config["games"][key]["message"]
                    )[:240]
        except (TypeError, ValueError):
            app.logger.exception("Invalid game maintenance configuration")

    return config


def write_maintenance_config(cursor, config):
    cursor.execute("""
        INSERT INTO mbot_app_settings(setting_key,setting_value,updated_at)
        VALUES(%s,%s,NOW())
        ON CONFLICT(setting_key) DO UPDATE
        SET setting_value=EXCLUDED.setting_value, updated_at=NOW()
    """, (MAINTENANCE_SETTING_KEY, json.dumps(config, ensure_ascii=False)))


_MAINTENANCE_CACHE = {"expires": 0.0, "config": None}
_MAINTENANCE_CACHE_LOCK = threading.Lock()
MAINTENANCE_CACHE_SECONDS = 2.0

def get_cached_maintenance_config():
    now = time.monotonic()
    cached = _MAINTENANCE_CACHE
    if cached["config"] is not None and now < cached["expires"]:
        return cached["config"]
    with _MAINTENANCE_CACHE_LOCK:
        now = time.monotonic()
        if _MAINTENANCE_CACHE["config"] is not None and now < _MAINTENANCE_CACHE["expires"]:
            return _MAINTENANCE_CACHE["config"]
        with db_connection() as connection:
            with connection.cursor() as cursor:
                config = read_maintenance_config(cursor)
        _MAINTENANCE_CACHE["config"] = config
        _MAINTENANCE_CACHE["expires"] = time.monotonic() + MAINTENANCE_CACHE_SECONDS
        return config

def invalidate_maintenance_cache(config=None):
    with _MAINTENANCE_CACHE_LOCK:
        _MAINTENANCE_CACHE["config"] = config
        _MAINTENANCE_CACHE["expires"] = time.monotonic() + MAINTENANCE_CACHE_SECONDS if config is not None else 0.0

@app.before_request
def enforce_game_maintenance():
    path = request.path.lower()
    game = GAME_PAGE_PATHS.get(path)
    if game is None:
        for prefix, game_key in GAME_API_PREFIXES.items():
            if path.startswith(prefix):
                game = game_key
                break
    if game is None:
        return None
    try:
        config = get_cached_maintenance_config()
        game_config = config["games"].get(game, {})
        if not config["enabled"] and not game_config.get("enabled"):
            return None
        message = config["message"] if config["enabled"] else game_config.get("message", "メンテナンス中です。")
        if path.startswith("/api/"):
            return jsonify({"error": "maintenance", "game": game,
                            "message": message}), 503
        return redirect("/maintenance.html?game=" + game)
    except Exception:
        # A settings-store outage must not unexpectedly take every game offline.
        app.logger.exception("Could not read game maintenance configuration")
        return None


@app.get("/api/owner/maintenance")
def api_owner_maintenance_get():
    if not is_owner():
        return jsonify({"ok": False, "error": "forbidden"}), 403
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                config = read_maintenance_config(cursor)
        return jsonify({"ok": True, **config})
    except Exception:
        app.logger.exception("Could not read owner maintenance configuration")
        return jsonify({"ok": False, "error": "maintenance_unavailable"}), 503


@app.post("/api/owner/maintenance")
def api_owner_maintenance_post():
    if not is_owner():
        current_user = session.get("user") or {}
        app.logger.warning(
            "Maintenance save forbidden: session_user_id=%r owner_id_configured=%s",
            current_user.get("id"), bool(OWNER_DISCORD_ID)
        )
        return jsonify({"ok": False, "error": "owner_auth_failed"}), 403
    data = request.get_json(silent=True) or {}
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                config = read_maintenance_config(cursor)
                if isinstance(data.get("games"), dict):
                    skipped_games = []
                    for game, game_data in data["games"].items():
                        if game not in GAME_MAINTENANCE or not isinstance(game_data, dict):
                            skipped_games.append(str(game))
                            continue
                        item = config["games"][game]
                        item["enabled"] = bool(game_data.get("enabled"))
                        item["message"] = str(game_data.get("message") or item["message"])[:240]
                    config["enabled"] = bool(data.get("enabled"))
                    config["message"] = str(data.get("message") or config["message"])[:240]
                    result = {"ok": True, "enabled": config["enabled"],
                              "message": config["message"], "skipped_games": skipped_games}
                elif "game" in data:
                    game = str(data.get("game") or "")
                    if game not in GAME_MAINTENANCE:
                        return jsonify({"ok": False, "error": "invalid_game",
                                        "received_game": game,
                                        "valid_games": list(GAME_MAINTENANCE)}), 400
                    item = config["games"][game]
                    item["enabled"] = bool(data.get("enabled"))
                    item["message"] = str(data.get("message") or item["message"])[:240]
                    result = {"ok": True, "game": game, **item}
                else:
                    config["enabled"] = bool(data.get("enabled"))
                    config["message"] = str(data.get("message") or config["message"])[:240]
                    result = {"ok": True, "enabled": config["enabled"],
                              "message": config["message"]}
                write_maintenance_config(cursor, config)
            connection.commit()
        invalidate_maintenance_cache(config)
        return jsonify(result)
    except Exception:
        app.logger.exception("Could not save owner maintenance configuration")
        return jsonify({"ok": False, "error": "maintenance_save_failed"}), 503


@app.get("/api/maintenance-status")
def api_maintenance_status():
    game = request.args.get("game", "")
    if game not in GAME_MAINTENANCE:
        return jsonify({"enabled": False})
    try:
        config = get_cached_maintenance_config()
        item = config["games"].get(game, {})
        enabled = bool(config["enabled"] or item.get("enabled"))
        message = config["message"] if config["enabled"] else item.get("message", "")
        return jsonify({"enabled": enabled, "message": message})
    except Exception:
        return jsonify({"enabled": False})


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


@app.after_request
def inject_global_game_header(response):
    # Add one shared navigation and OWO-only wallet to every game HTML page.
    if (response.mimetype == "text/html" and request.path != "/"
            and not request.path.startswith(("/api/", "/login", "/callback", "/logout"))
            and response.status_code == 200):
        try:
            response.direct_passthrough = False
            html = response.get_data(as_text=True)
            if "</head>" in html and "global-header.js" not in html:
                assets = '<link rel="stylesheet" href="/global-header.css?v=20270102-8"><script defer src="/global-header.js?v=20270102-8"></script><script defer src="/mbot-win-overlay.js?v=20261213-3"></script>'
                html = html.replace("</head>", assets + "</head>", 1)
                response.set_data(html)
        except Exception:
            app.logger.exception("Could not inject global game header")
    return response


def read_owo_score(discord_user_id, request_id="-", return_meta=False):
    user_id = str(discord_user_id)
    db_metrics = {
        "connection_ms": 0.0, "query_ms": 0.0,
        "remote_sync_ms": 0.0, "sync_ran": False,
    }

    def _load_from_turso():
        connection_started = time.perf_counter()
        with db_connection(DATABASE_URL, connect_timeout=2, read_only=True) as connection:
            db_metrics["connection_ms"] = (time.perf_counter() - connection_started) * 1000
            query_started = time.perf_counter()
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id = %s",
                    (user_id,),
                )
                row = cursor.fetchone()
            db_metrics["query_ms"] = (time.perf_counter() - query_started) * 1000
        # Read-only transactions never call remote sync. The embedded replica
        # is read locally; writes perform sync in TursoConnection.commit().
        return int(row[0]) if row else 0

    cache_started = time.perf_counter()
    score, cache_hit, cache_state = get_cached_owo_balance(
        user_id, _load_from_turso, ttl_seconds=3.0, stale_seconds=30.0,
        request_id=request_id, return_meta=True,
    )
    metrics = dict(db_metrics)
    metrics.update({
        "cache": cache_state,
        "stale": cache_state == "stale",
        "cache_elapsed_ms": (time.perf_counter() - cache_started) * 1000,
    })
    if return_meta:
        return score, metrics
    return score

def read_score(discord_user_id):
    # Read the same JSONB object the Discord bot uses. The web app never writes scores.
    with db_connection(DATABASE_URL, connect_timeout=8, read_only=True) as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT payload ->> %s FROM bot_json_data WHERE data_key = %s",
                (str(discord_user_id), SCORE_DATA_KEY),
            )
            row = cursor.fetchone()
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0


@app.get("/mroyal-play-load-icon.png")
def mroyal_play_load_icon():
    # Stable direct URL for the shared MROYAL PLAY loading image.
    return send_from_directory(
        os.path.join(BASE_DIR, "common-assets"),
        "B7C3765F-233B-4745-A704-B451E87B6917.png",
        mimetype="image/png",
        max_age=3600,
    )


@app.get("/common-assets/<path:filename>")
def common_game_asset(filename):
    # Shared images, icons, audio and fonts used by every Mbot Web game.
    asset_root = os.path.abspath(os.path.join(BASE_DIR, "common-assets"))
    requested_path = os.path.abspath(os.path.join(asset_root, filename))
    if os.path.commonpath([requested_path, asset_root]) != asset_root:
        return ("Not found", 404)
    if not os.path.isfile(requested_path):
        return ("Common asset not found", 404)
    return send_from_directory(
        os.path.dirname(requested_path),
        os.path.basename(requested_path),
        mimetype=mimetypes.guess_type(requested_path)[0] or "application/octet-stream",
        max_age=3600,
    )


@lru_cache(maxsize=8)
def _game_icon_archive_index(archive_path):
    """Build a basename lookup once instead of scanning ZIP metadata per request."""
    index = {}
    with zipfile.ZipFile(archive_path) as archive:
        for member_name in archive.namelist():
            if not member_name.endswith("/"):
                index.setdefault(os.path.basename(member_name), member_name)
    return index


@lru_cache(maxsize=96)
def _read_game_icon_archive_member(archive_path, member_name):
    with zipfile.ZipFile(archive_path) as archive:
        return archive.read(member_name)


@app.get("/api/game-icons")
def list_uploaded_game_icons():
    """List every lobby icon stored persistently in Turso."""
    try:
        with db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_uploaded_game_icons (
                    icon_id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL,
                    display_name TEXT NOT NULL, mime_type TEXT NOT NULL,
                    image_data BLOB NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                cursor.execute("SELECT icon_id,filename,display_name,created_at FROM web_uploaded_game_icons ORDER BY icon_id")
                rows = cursor.fetchall()
        icons = [{"id":r[0],"filename":r[1],"name":r[2],"url":"/api/game-icons/"+str(r[0]),"updated":r[3]} for r in rows]
        return jsonify({"icons":icons,"count":len(icons)})
    except Exception:
        app.logger.exception("Could not list uploaded game icons")
        return jsonify({"icons":[],"count":0,"error":"icon_storage_unavailable"}),503


@app.get("/api/game-icons/<int:icon_id>")
def uploaded_game_icon_file(icon_id):
    try:
        with db_connection(read_only=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT filename,mime_type,image_data FROM web_uploaded_game_icons WHERE icon_id=%s",(icon_id,))
                row=cursor.fetchone()
        if not row: return jsonify({"error":"not_found"}),404
        response=send_file(BytesIO(bytes(row[2])),mimetype=row[1],download_name=row[0],max_age=3600)
        response.headers["X-Content-Type-Options"]="nosniff"
        return response
    except Exception:
        app.logger.exception("Could not serve uploaded game icon")
        return jsonify({"error":"icon_unavailable"}),503


@app.post("/api/owner/game-icons")
def upload_owner_game_icons():
    if not is_owner(): return jsonify({"ok":False,"error":"forbidden"}),403
    token=session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token")!=token:
        return jsonify({"ok":False,"error":"csrf_failed"}),403
    files=request.files.getlist("files")
    if not files: return jsonify({"ok":False,"error":"no_files"}),400
    prepared=[]; total=0
    allowed={"PNG":"image/png","JPEG":"image/jpeg","WEBP":"image/webp"}
    for uploaded in files:
        raw=uploaded.read(8*1024*1024+1)
        if not raw or len(raw)>8*1024*1024:
            return jsonify({"ok":False,"error":"file_too_large","filename":uploaded.filename}),400
        total+=len(raw)
        if total>64*1024*1024: return jsonify({"ok":False,"error":"batch_too_large"}),400
        try:
            with Image.open(BytesIO(raw)) as image: image.verify(); fmt=image.format
            if fmt not in allowed: return jsonify({"ok":False,"error":"unsupported_image","filename":uploaded.filename}),400
        except Exception:
            return jsonify({"ok":False,"error":"invalid_image","filename":uploaded.filename}),400
        original=os.path.basename(uploaded.filename or "game-icon")
        stem=os.path.splitext(original)[0][:80] or "game-icon"
        display=re.sub(r"[^A-Za-z0-9ぁ-んァ-ヶ一-龠_-]+","-",stem).strip("-") or "game-icon"
        filename=display+"-"+secrets.token_hex(4)+os.path.splitext(original)[1].lower()
        prepared.append((filename,stem,allowed[fmt],raw))
    try:
        with db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_uploaded_game_icons (
                    icon_id INTEGER PRIMARY KEY AUTOINCREMENT, filename TEXT NOT NULL,
                    display_name TEXT NOT NULL, mime_type TEXT NOT NULL,
                    image_data BLOB NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
                for filename,display,mime,raw in prepared:
                    cursor.execute("INSERT INTO web_uploaded_game_icons(filename,display_name,mime_type,image_data) VALUES(%s,%s,%s,%s)",(filename,display,mime,raw))
            connection.commit()
        return jsonify({"ok":True,"uploaded":len(prepared)})
    except Exception:
        app.logger.exception("Bulk game icon upload failed")
        return jsonify({"ok":False,"error":"icon_storage_unavailable"}),503


@app.get("/game-icon-webp/<path:filename>")
def game_icon_webp_file(filename):
    # Use the same public URL convention as every other MBET ORIGINAL WebP icon.
    icon_dir = os.path.join(BASE_DIR, "game-icon-webp")
    safe_name = os.path.basename(filename)
    if safe_name != filename or not safe_name.lower().endswith(".webp"):
        return "", 404
    if not os.path.isfile(os.path.join(icon_dir, safe_name)):
        return "", 404
    response = send_from_directory(icon_dir, safe_name, mimetype="image/webp", max_age=3600)
    response.headers["Cache-Control"] = "public, max-age=3600"
    return response


@app.get("/game-icon-originals/<path:filename>")
def original_game_icon_file(filename):
    # Serve original uploaded lobby artwork without modifying the source bytes.
    if os.path.basename(filename) != filename:
        return ("", 404)
    original_dir = os.path.join(BASE_DIR, "game-icon-originals")
    original_path = os.path.abspath(os.path.join(original_dir, filename))
    if not os.path.isfile(original_path):
        return ("", 404)
    return send_from_directory(
        original_dir,
        filename,
        mimetype=mimetypes.guess_type(filename)[0] or "application/octet-stream",
        max_age=3600
    )

@app.get("/game-icon/<path:filename>")
def game_icon_file(filename):
    # Serve game-specific uploaded artwork from nested folders (e.g. game-icons/crazy-time).
    if "/" in filename or "\\" in filename:
        requested_path = os.path.abspath(os.path.join(BASE_DIR, "game-icons", filename))
        icon_root = os.path.abspath(os.path.join(BASE_DIR, "game-icons"))
        if os.path.commonpath([requested_path, icon_root]) == icon_root and os.path.isfile(requested_path):
            return send_from_directory(os.path.dirname(requested_path),
                                       os.path.basename(requested_path),
                                       mimetype=mimetypes.guess_type(requested_path)[0] or "application/octet-stream",
                                       max_age=3600)
    # MINE artwork was uploaded to the web root; expose it through the icon route.
    if filename == "mine.png":
        return send_from_directory(BASE_DIR, "1F9C59F1-3EC4-427B-B4BA-2EC4FFD1EB46.png")
    # CHICKEN ROAD artwork is stored in the web root; expose it through the icon route.
    if filename == "chicken_road.png":
        return send_from_directory(BASE_DIR, "4F0100EA-1040-4D0F-836D-BF9BA47AECB9.png")
    # Prefer the original standalone Classic Road PNG when present.
    # If it is not extracted into web/, continue to the ZIP lookup below.
    if filename == "chicken_classic_road.png":
        original_icon = os.path.join(BASE_DIR, "CCBD4B37-1B30-4507-B8BB-A179B801A8C4.png")
        if os.path.isfile(original_icon):
            return send_from_directory(BASE_DIR, os.path.basename(original_icon),
                                      mimetype="image/png", max_age=3600)

    # Uploaded lobby icons live in the dedicated plural game-icons folder.
    uploaded_icon_dir = os.path.join(BASE_DIR, "game-icons")
    uploaded_icon_path = os.path.join(uploaded_icon_dir, os.path.basename(filename))
    if os.path.isfile(uploaded_icon_path):
        return send_from_directory(uploaded_icon_dir, os.path.basename(filename))

    # WebP lobby artwork is stored in the dedicated game-icon-webp directory.
    webp_icon_dir = os.path.join(BASE_DIR, "game-icon-webp")
    webp_icon_path = os.path.join(webp_icon_dir, os.path.basename(filename))
    if os.path.isfile(webp_icon_path):
        return send_from_directory(webp_icon_dir, os.path.basename(filename),
                                   mimetype="image/webp", max_age=3600)

    direct_icon_dir = os.path.join(BASE_DIR, "game-icon")
    direct_icon_path = os.path.join(direct_icon_dir, os.path.basename(filename))
    if os.path.isfile(direct_icon_path):
        return send_from_directory(direct_icon_dir, os.path.basename(filename))

    # First serve an extracted icon when present.
    icon_dir = os.path.join(BASE_DIR, "assets", "game-icons")
    icon_path = os.path.join(icon_dir, os.path.basename(filename))
    if os.path.isfile(icon_path):
        return send_from_directory(icon_dir, os.path.basename(filename))

    # Archive indexes and image bytes are cached per worker. The previous
    # implementation reopened and rescanned a 46 MB ZIP for every icon request.
    requested = os.path.basename(filename)
    requested_names = {requested}
    if requested == "chicken_classic_road.png":
        requested_names.add("CCBD4B37-1B30-4507-B8BB-A179B801A8C4.png")
    if requested == "chicken_classic_road.webp":
        requested_names.add("CCBD4B37-1B30-4507-B8BB-A179B801A8C4.webp")
    archive_paths = (
        os.path.join(BASE_DIR, "all-game-icons.zip"),
        os.path.join(os.path.dirname(BASE_DIR), "images.zip"),
        os.path.join(BASE_DIR, "images.zip"),
    )
    for archive_path in archive_paths:
        if not os.path.isfile(archive_path):
            continue
        index = _game_icon_archive_index(archive_path)
        for candidate in requested_names:
            member_name = index.get(candidate)
            if member_name:
                data = _read_game_icon_archive_member(archive_path, member_name)
                mime = mimetypes.guess_type(requested)[0] or "application/octet-stream"
                return send_file(BytesIO(data), mimetype=mime, download_name=requested,
                                 conditional=True, max_age=31536000)
    return ("Game icon not found", 404)


@app.get("/bj-rules-transparent.png")
def blackjack_rules_artwork():
    return send_from_directory(BASE_DIR, "無題120_20261211114046.png", mimetype="image/png", max_age=3600)


@app.get("/mbet-sw.js")
def mbet_service_worker():
    response = send_from_directory(BASE_DIR, "mbet-sw.js", mimetype="application/javascript")
    response.headers["Cache-Control"] = "no-cache"
    response.headers["Service-Worker-Allowed"] = "/"
    return response


@app.get("/global-header.js")
def global_header_js():
    return send_from_directory(BASE_DIR, "global-header.js", mimetype="application/javascript")


@app.get("/global-header.css")
def global_header_css():
    return send_from_directory(BASE_DIR, "global-header.css", mimetype="text/css")


@app.get("/mbet-home-icon.png")
@app.get("/apple-touch-icon.png")
@app.get("/favicon.png")
def mbet_home_icon_file():
    # Public icon endpoint: must return PNG bytes directly without Discord login.
    # Serve the actual MBET logo artwork as the home-screen icon.
    # This endpoint is intentionally public and must never invoke Discord OAuth.
    icon_dir = os.path.join(BASE_DIR, "game-icon-originals")
    response = send_from_directory(
        icon_dir,
        "44BECEA8-76EF-416A-9F91-77E9B8B7E5A2.png",
        mimetype="image/png",
        max_age=3600,
    )
    response.headers["Content-Type"] = "image/png"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@app.get("/")
def home():
    # Always serve the current lobby HTML; Safari must not reuse an old owner menu.
    response = send_from_directory(BASE_DIR, "index.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/oripa")
def oripa_page():
    response = send_from_directory(BASE_DIR, "oripa.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/api/oripa/stb")
def stb_oripa_api():
    try:
        with db_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT payload FROM bot_json_data WHERE data_key = %s LIMIT 1",
                    ("oripa_admin_data.json",),
                )
                row = cursor.fetchone()
        payload = row[0] if row else {"items": []}
        if isinstance(payload, str):
            payload = json.loads(payload)
        items = payload.get("items", []) if isinstance(payload, dict) else []
        items = [
            item for item in items
            if isinstance(item, dict) and str(item.get("type", "")).upper() == "STB ORIPA"
        ]
        response = jsonify({"items": items})
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return response
    except Exception:
        app.logger.exception("Could not load STB ORIPA data")
        return jsonify({"error": "oripa_unavailable", "items": []}), 503


@app.get("/sports")
@app.get("/sports/")
def sports_page():
    response = send_from_directory(BASE_DIR, "sports.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


# PREMIER LEAGUE FIXTURES — refreshed from ESPN's public football scoreboard.
_sports_fixtures_cache = {"expires": 0, "data": None}
_sports_fixtures_lock = threading.Lock()

@app.get("/api/sports/fixtures")
def sports_fixtures_api():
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
            from datetime import datetime, timedelta, timezone
            jst = timezone(timedelta(hours=9))
            today = datetime.now(jst).date()
            last_day = today + timedelta(days=90)

            # ESPN's soccer scoreboard rejects date ranges on some league feeds.
            # Request each calendar year separately, then filter to the next 90 days.
            years = range(today.year, last_day.year + 1)
            events_by_id = {}
            for year in years:
                url = ("https://site.api.espn.com/apis/site/v2/sports/soccer/eng.1/scoreboard"
                       + "?limit=500&dates=" + str(year))
                req = Request(url, headers={
                    "User-Agent": "Mozilla/5.0 (compatible; MBET-Sports/1.0)",
                    "Accept": "application/json",
                })
                with urlopen(req, timeout=15) as upstream:
                    payload = json.loads(upstream.read().decode("utf-8"))
                for event in payload.get("events", []):
                    event_id = str(event.get("id") or "")
                    if event_id:
                        events_by_id[event_id] = event

            matches = []
            for event in events_by_id.values():
                competitions = event.get("competitions") or []
                if not competitions:
                    continue
                competitors = competitions[0].get("competitors") or []
                home = next((x for x in competitors if x.get("homeAway") == "home"), None)
                away = next((x for x in competitors if x.get("homeAway") == "away"), None)
                if not home or not away:
                    continue
                status = (event.get("status") or {}).get("type") or {}
                state = str(status.get("state") or "pre").lower()
                if status.get("completed") or state in ("post", "final", "completed"):
                    continue
                if state not in ("pre", "in", "live"):
                    continue
                try:
                    kickoff = datetime.fromisoformat(event["date"].replace("Z", "+00:00")).astimezone(jst)
                    if kickoff.date() < today or kickoff.date() > last_day:
                        continue
                    date_label = kickoff.strftime("%Y/%m/%d（%a）")
                    time_label = kickoff.strftime("%H:%M")
                except Exception:
                    continue

                def public_team(item):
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
                    "home": public_team(home),
                    "away": public_team(away),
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
            app.logger.exception("Premier League fixture refresh failed")
            if _sports_fixtures_cache["data"] is None:
                return jsonify({
                    "ok": False,
                    "error": "fixture_source_unavailable",
                    "matches": [],
                }), 503
            data = dict(_sports_fixtures_cache["data"])
            data["stale"] = True

    response = jsonify(data)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/welcome-bonus")
def welcome_bonus_page():
    response = send_from_directory(BASE_DIR, "welcome_bonus.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response



@app.get("/chat")
def support_chat_page():
    """Serve the lobby and open its support chat on the dedicated /chat URL."""
    response = send_from_directory(BASE_DIR, "index.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/plinko")
@app.get("/plinko.html")
def plinko_page():
    # Always serve the current PLINKO page; mobile Safari must not reuse stale HTML.
    response = send_from_directory(BASE_DIR, "plinko.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/crazy-time")
@app.get("/crazy-time/")
@app.get("/crazy-time.html")
def crazy_time_page():
    return send_from_directory(BASE_DIR, "crazy_time.html")


@app.get("/royal-jewel-blast")
@app.get("/royal-jewel-blast/")
def royal_jewel_blast_page():
    response = send_from_directory(BASE_DIR, "royal-jewel-blast.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/royal-jewel-blast/logo.png")
def royal_jewel_blast_logo():
    # Serve the checked-in PNG directly; no ZIP extraction or runtime lookup.
    response = send_from_directory(
        os.path.join(BASE_DIR, "Royal Jewel Blast"),
        "50C69E6F-CE64-414D-8661-2746891D8D4D.png",
        mimetype="image/png",
        conditional=True,
        max_age=0,
    )
    response.headers["Cache-Control"] = "public, max-age=300"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.get("/cheeseslot")
@app.get("/cheeseslot.html")
def cheeseslot_page():
    response = send_from_directory(BASE_DIR, "cheeseslot.html")
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/videoslot")
@app.get("/videoslot.html")
def videoslot_page():
    response = send_from_directory(BASE_DIR, "videoslot.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/mbot-win-overlay.js")
def mbot_win_overlay_asset():
    response = send_from_directory(BASE_DIR, "mbot-win-overlay.js")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.get("/blackjack_tables.html")
@app.get("/blackjack_3d_table.html")
@app.get("/blackjack/3d")
@app.get("/blackjack")
@app.get("/blackjack.html")
@app.get("/blackjack/online")
@app.get("/blackjack-online")
@app.get("/blackjack/online-3d")
@app.get("/blackjack/3d/online")
def blackjack_3d_online_page():
    response = send_from_directory(BASE_DIR, "blackjack_3d_online.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


# ==================================================
# TREASURE HUNT — Web version (same virtual-score score as Mbot)
# ==================================================

TH_LANES = 9
TH_GREEN_DEPTH = 3
TH_BROWN_DEPTH = 6
TH_TOTAL_DEPTH = TH_GREEN_DEPTH + TH_BROWN_DEPTH
TH_DEFAULTS = {
    "rock_chance": 50, "diamond_chance": 70, "chest_chance": 25,
    "green_min": 7, "green_max": 13,
    "diamond_payouts": {"small": 4, "medium": 12, "big": 60},
    "chest_payout": 120,
}

def th_ensure_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_th_rounds (
            round_id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            bet BIGINT NOT NULL,
            state JSONB NOT NULL,
            finished BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ,
            currency TEXT NOT NULL DEFAULT 'OWO'
        )
    """)
    cursor.execute("ALTER TABLE web_th_rounds ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'OWO'")
    # Run the legacy-currency migration only when there is something to migrate.
    # Most calls are state polling, so avoid turning every read into a write/sync.
    cursor.execute("SELECT 1 FROM web_th_rounds WHERE currency <> 'OWO' AND finished=FALSE LIMIT 1")
    if cursor.fetchone():
        cursor.execute("UPDATE web_th_rounds SET currency='OWO' WHERE currency <> 'OWO' AND finished=FALSE")
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS web_th_active_user_idx
        ON web_th_rounds(user_id) WHERE finished = FALSE
    """)

def th_make_state(lane):
    import random
    money_cell = [secrets.randbelow(TH_LANES), secrets.randbelow(TH_GREEN_DEPTH)]
    diamonds = [
        secrets.randbelow(TH_BROWN_DEPTH) if secrets.randbelow(100) < TH_DEFAULTS["diamond_chance"] else None
        for _ in range(TH_LANES)
    ]
    chest = None
    if secrets.randbelow(100) < TH_DEFAULTS["chest_chance"]:
        below = [[ln, d] for ln in range(TH_LANES) for d in range(TH_BROWN_DEPTH)
                 if diamonds[ln] is not None and d > diamonds[ln]]
        possible = [[ln, d] for ln in range(TH_LANES) for d in range(TH_BROWN_DEPTH)
                    if diamonds[ln] != d]
        chest = random.choice(below if below and secrets.randbelow(100) < 80 else possible)
    rocks = []
    for ln in range(TH_LANES):
        if secrets.randbelow(100) < TH_DEFAULTS["rock_chance"]:
            possible = [d for d in range(TH_BROWN_DEPTH)
                        if diamonds[ln] != d and chest != [ln, d]]
            if possible:
                rocks.append([ln, random.choice(possible)])
    return {
        "lane": lane, "money_cell": money_cell, "diamonds": diamonds,
        "chest": chest, "rocks": rocks, "depth": 0,
        "revealed": [[None for _ in range(TH_TOTAL_DEPTH)] for _ in range(TH_LANES)],
        "digs": 0, "profit": 0, "found": [],
    }

def th_public_state(state, finished=False):
    board = []
    for depth in range(TH_TOTAL_DEPTH):
        row = []
        for lane in range(TH_LANES):
            cell = state["revealed"][lane][depth]
            if finished:
                if depth < TH_GREEN_DEPTH:
                    cell = "💰" if state["money_cell"] == [lane, depth] else "🟩"
                else:
                    brown = depth - TH_GREEN_DEPTH
                    if state["diamonds"][lane] == brown:
                        cell = "💎"
                    elif state["chest"] == [lane, brown]:
                        cell = "🪎"
                    elif [lane, brown] in state["rocks"]:
                        cell = "🪨"
                    else:
                        cell = "🟫"
            elif cell is None:
                cell = "🟩" if depth < TH_GREEN_DEPTH else "🟫"
            row.append(cell)
        board.append(row)
    return {
        "lane": state["lane"], "depth": state["depth"], "digs": state["digs"],
        "profit": state["profit"], "found": state["found"][-5:],
        "board": board, "finished": finished,
    }

def th_read_score_for_update(cursor, user_id):
    cursor.execute(
        "INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING",
        (str(user_id),),
    )
    cursor.execute(
        "SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE",
        (str(user_id),),
    )
    return int(cursor.fetchone()[0] or 0)

def th_write_score(cursor, user_id, score):
    cursor.execute(
        "UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
        (int(score), str(user_id)),
    )

def th_require_user():
    user = session.get("user")
    if not user:
        return None
    return str(user.get("id"))

@app.get("/th")
@app.get("/th.html")
def treasure_hunt_page():
    return send_from_directory(BASE_DIR, "th.html")

@app.get("/api/th/state")
def api_th_state():
    user_id = th_require_user()
    if not user_id:
        return jsonify({"error": "login_required"}), 401
    requested_currency = "OWO"
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                th_ensure_tables(cursor)
                cursor.execute("""
                    SELECT round_id, bet, state, finished, currency FROM web_th_rounds
                    WHERE user_id=%s AND finished=FALSE ORDER BY round_id DESC LIMIT 1
                """, (user_id,))
                row = cursor.fetchone()
                currency = "OWO"
                score = excavation_read_score(cursor, user_id, currency)
        active = None
        if row:
            raw = row[2]
            state = raw if isinstance(raw, dict) else json.loads(raw)
            active = {"round_id": int(row[0]), "bet": int(row[1]), **th_public_state(state)}
        return jsonify({"balance": score, "currency": currency, "active": active})
    except Exception:
        app.logger.exception("TH state failed")
        return jsonify({"error": "state_unavailable"}), 503

@app.post("/api/th/start")
def api_th_start():
    user_id = th_require_user()
    if not user_id:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    currency = "OWO"
    if currency is None:
        return jsonify({"error": "invalid_currency"}), 400
    try:
        bet = int(data.get("bet"))
        lane = int(data.get("lane"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_request"}), 400
    if bet < 1 or bet > 1000000 or lane < 1 or lane > TH_LANES:
        return jsonify({"error": "invalid_request", "message": "BETは1〜1,000,000、レーンは1〜9で指定してね。"}), 400
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                th_ensure_tables(cursor)
                cursor.execute("SELECT round_id FROM web_th_rounds WHERE user_id=%s AND finished=FALSE FOR UPDATE", (user_id,))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のTHを先に終了してね。"}), 409
                score = excavation_read_score(cursor, user_id, currency, lock=True)
                # Recheck after taking the shared-score row lock to prevent parallel starts.
                cursor.execute("SELECT round_id FROM web_th_rounds WHERE user_id=%s AND finished=FALSE FOR UPDATE", (user_id,))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のTHを先に終了してね。"}), 409
                if score < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りないよ。"}), 400
                state = th_make_state(lane - 1)
                cursor.execute(
                    "INSERT INTO web_th_rounds(user_id,bet,state,currency) VALUES(%s,%s,%s::jsonb,%s) RETURNING round_id",
                    (user_id, bet, json.dumps(state, ensure_ascii=False), currency),
                )
                round_id = int(cursor.fetchone()[0])
            connection.commit()
        return jsonify({"ok": True, "round_id": round_id, "bet": bet, "currency": currency,
                        "balance": score, **th_public_state(state)})
    except Exception:
        app.logger.exception("TH start failed")
        return jsonify({"error": "start_failed"}), 503

@app.post("/api/th/action")
def api_th_action():
    user_id = th_require_user()
    if not user_id:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    action = data.get("action")
    if action not in ("dig", "all", "fin"):
        return jsonify({"error": "invalid_action"}), 400
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                th_ensure_tables(cursor)
                cursor.execute("""
                    SELECT round_id, bet, state, currency FROM web_th_rounds
                    WHERE user_id=%s AND finished=FALSE ORDER BY round_id DESC
                    LIMIT 1 FOR UPDATE
                """, (user_id,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error": "no_active_round"}), 404
                round_id, bet, raw, currency = int(row[0]), int(row[1]), row[2], "OWO"
                state = raw if isinstance(raw, dict) else json.loads(raw)
                score = excavation_read_score(cursor, user_id, currency, lock=True)
                if action == "fin":
                    cursor.execute("UPDATE web_th_rounds SET finished=TRUE, finished_at=NOW() WHERE round_id=%s", (round_id,))
                    connection.commit()
                    return jsonify({"ok": True, "balance": score, "bet": bet,
                                    **th_public_state(state, finished=True)})
                lane = int(state["lane"])
                start = int(state["depth"])
                if start >= TH_TOTAL_DEPTH:
                    connection.rollback()
                    return jsonify({"error": "lane_complete"}), 409
                end = TH_TOTAL_DEPTH if action == "all" else min(TH_TOTAL_DEPTH, start + 1)
                total_cost = sum(bet * (2 if [lane, d - TH_GREEN_DEPTH] in state["rocks"] and d >= TH_GREEN_DEPTH else 1)
                                 for d in range(start, end))
                if score < total_cost:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りないよ。",
                                    "required": total_cost, "balance": score}), 400
                results = []
                for depth in range(start, end):
                    brown = depth - TH_GREEN_DEPTH
                    rock = depth >= TH_GREEN_DEPTH and [lane, brown] in state["rocks"]
                    cost = bet * (2 if rock else 1)
                    score -= cost
                    state["profit"] -= cost
                    state["digs"] += 1
                    result = None
                    if depth < TH_GREEN_DEPTH:
                        if state["money_cell"] == [lane, depth]:
                            multiplier = TH_DEFAULTS["green_min"] + secrets.randbelow(TH_DEFAULTS["green_max"] - TH_DEFAULTS["green_min"] + 1)
                            payout = bet * multiplier
                            score += payout
                            state["profit"] += payout
                            result = {"icon":"💰", "name":"Green Money", "multiplier":multiplier, "payout":payout}
                            state["revealed"][lane][depth] = "💰"
                        else:
                            state["revealed"][lane][depth] = "⬛"
                    elif rock:
                        state["revealed"][lane][depth] = "🪨"
                        result = {"icon":"🪨", "name":"ROCK", "cost":cost}
                    elif state["diamonds"][lane] == brown:
                        roll = secrets.randbelow(100)
                        kind = "small" if roll < 75 else ("medium" if roll < 99 else "big")
                        multiplier = TH_DEFAULTS["diamond_payouts"][kind]
                        payout = bet * multiplier
                        score += payout
                        state["profit"] += payout
                        result = {"icon":"💎", "name":kind.upper()+" DIAMOND", "multiplier":multiplier, "payout":payout}
                        state["revealed"][lane][depth] = "💎"
                    elif state["chest"] == [lane, brown]:
                        multiplier = TH_DEFAULTS["chest_payout"]
                        payout = bet * multiplier
                        score += payout
                        state["profit"] += payout
                        result = {"icon":"🪎", "name":"TREASURE CHEST", "multiplier":multiplier, "payout":payout}
                        state["revealed"][lane][depth] = "🪎"
                    else:
                        state["revealed"][lane][depth] = "⬛"
                    state["depth"] = depth + 1
                    if result:
                        state["found"].append(result)
                        results.append(result)
                excavation_write_score(cursor, user_id, currency, score)
                finished = state["depth"] >= TH_TOTAL_DEPTH
                cursor.execute("""
                    UPDATE web_th_rounds SET state=%s::jsonb, finished=%s,
                        finished_at=CASE WHEN %s THEN NOW() ELSE NULL END
                    WHERE round_id=%s
                """, (json.dumps(state, ensure_ascii=False), finished, finished, round_id))
            action_win = sum(int(x.get("payout", 0)) for x in results if isinstance(x, dict))
            action_net = action_win - total_cost
            record_web_game_activity(
                cursor, session.get('user') or {'id':user_id},
                'TREASURE HUNT', currency, bet, action_win, action_net
            )
            connection.commit()
        if finished:
            queue_th_final_win_log(session.get("user") or {}, int(state.get("profit", 0)), currency)
        return jsonify({"ok": True, "round_id": round_id, "bet": bet, "currency": currency, "balance": score,
                        "results": results, **th_public_state(state, finished=finished)})
    except Exception:
        app.logger.exception("TH action failed")
        return jsonify({"error": "action_failed", "message": "処理に失敗したよ。残高を確認してね。"}), 503




# ==================================================
# EXCAVATION — OWO-only virtual-score game
# ==================================================
EXCAVATION_SYMBOLS = [
    {"icon": "⛏️", "name": "PICKAXE", "power": 3},
    {"icon": "💎", "name": "DIAMOND", "power": 2},
    {"icon": "🪙", "name": "COIN", "power": 1},
    {"icon": "🏺", "name": "RELIC", "power": 1},
    {"icon": "🦴", "name": "FOSSIL", "power": 1},
    {"icon": "🔮", "name": "ORB", "power": 2},
]

def excavation_ensure(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_excavation_state (
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            state JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY(user_id, currency)
        )
    """)

def excavation_new_state():
    # 7 columns x 35 rows: 245 adjoining one-cell rock tiles.
    blocks = []
    for y in range(35):
        for x in range(7):
            blocks.append({
                "id": f"rock-{y}-{x}", "type": "rock",
                "x": x, "y": y, "w": 1, "h": 1,
                "hp": 1, "max_hp": 1, "icon": "🪨", "alive": True
            })
    return {"grid_version": 2, "columns": 7, "rows": 35,
            "blocks": blocks, "spins": 0, "opened": [], "jpc": False,
            "chests": {"red": {"hp": 15, "max_hp": 15},
                       "blue": {"hp": 10, "max_hp": 10},
                       "yellow": {"hp": 10, "max_hp": 10}}}


def excavation_ensure_chests(state):
    chests = state.setdefault("chests", {})
    for name, maximum in (("red", 15), ("blue", 10), ("yellow", 10)):
        chest = chests.setdefault(name, {})
        chest.setdefault("max_hp", maximum)
        chest.setdefault("hp", maximum)
        chest["hp"] = max(0, min(int(chest["hp"]), int(chest["max_hp"])))
    state["opened"] = [name for name, chest in chests.items() if int(chest["hp"]) <= 0]
    return state


def excavation_state_is_current(state):
    blocks = state.get("blocks") if isinstance(state, dict) else None
    if not isinstance(blocks, list) or len(blocks) != 245:
        return False
    coords = {(b.get("x"), b.get("y")) for b in blocks if isinstance(b, dict)}
    return (state.get("grid_version") == 2 and len(coords) == 245
            and all((x, y) in coords for y in range(35) for x in range(7))
            and all(b.get("type") == "rock" and b.get("w") == 1 and b.get("h") == 1
                    for b in blocks))

def excavation_read_score(cursor, user_id, currency, lock=False):
    if str(currency or "").upper() != "OWO":
        raise ValueError("OWO_ONLY")
    if currency == "OWO":
        # State/read APIs must not issue a no-op INSERT on every poll:
        # it marks the transaction dirty and forces an unnecessary Turso sync.
        # Only create/lock the balance row in paths that will write to it.
        if lock:
            cursor.execute(
                "INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING",
                (user_id,))
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s" +
                       (" FOR UPDATE" if lock else ""), (user_id,))
        row = cursor.fetchone()
        return int(row[0] or 0) if row else 0
    cursor.execute(
        "INSERT INTO bot_json_data(data_key,payload) VALUES(%s,'{}'::jsonb) ON CONFLICT(data_key) DO NOTHING",
        (SCORE_DATA_KEY,))
    cursor.execute(
        "SELECT COALESCE((payload ->> %s)::bigint,0) FROM bot_json_data WHERE data_key=%s" +
        (" FOR UPDATE" if lock else ""), (user_id, SCORE_DATA_KEY))
    return int(cursor.fetchone()[0] or 0)

def excavation_write_score(cursor, user_id, currency, score):
    if str(currency or "").upper() != "OWO":
        raise ValueError("OWO_ONLY")
    if currency == "OWO":
        cursor.execute("UPDATE web_owo_balances SET balance=%s WHERE user_id=%s",
                       (int(score), user_id))
    else:
        cursor.execute("""
            UPDATE bot_json_data
            SET payload=jsonb_set(COALESCE(payload,'{}'::jsonb),
                ARRAY[%s],to_jsonb(%s::bigint),TRUE)
            WHERE data_key=%s
        """, (user_id, int(score), SCORE_DATA_KEY))

@app.post("/api/crazy-time/spin")
def api_crazy_time_spin():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    kind = str(data.get("kind", ""))
    try:
        bet = int(data.get("bet", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_bet"}), 400
    counts = {"1": 21, "2": 13, "5": 7, "10": 4,
              "coin": 4, "cash": 2, "pachinko": 2, "crazy": 1}
    if kind not in counts or bet < 1 or bet > 1000000:
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    import random
    wheel = [label for label, count in counts.items() for _ in range(count)]
    outcome = random.choice(wheel)
    hit = outcome == kind
    # The four bonus spaces are visual placeholders until their bonus rounds are built.
    multiplier = int(kind) if hit and kind.isdigit() else (1 if hit else 0)
    payout = bet * multiplier
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (user_id,))
                score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance",
                                    "balance": score}), 400
                new_score = score - bet + payout
                excavation_write_score(cursor, user_id, "OWO", new_score)
                record_web_game_activity(cursor, user, "CRAZY TIME", "OWO",
                                          bet, payout, payout - bet)
            connection.commit()
        if payout > bet:
            queue_web_win_log(user, "CRAZY TIME", bet, payout, "OWO")
        return jsonify({"ok": True, "kind": kind, "outcome": outcome,
                        "hit": hit, "bet": bet, "multiplier": multiplier,
                        "payout": payout, "balance": new_score, "currency": "OWO"})
    except Exception:
        app.logger.exception("Crazy Time spin failed")
        return jsonify({"ok": False, "error": "spin_failed"}), 503


@app.get("/excavation")
@app.get("/excavation.html")
def excavation_page():
    return send_from_directory(BASE_DIR, "excavation.html")

@app.get("/api/excavation/state")
def api_excavation_state():
    user = session.get("user")
    if not user:
        return jsonify({"error":"login_required"}), 401
    currency = request.args.get("currency", "$")
    if currency not in ("$", "OWO"):
        return jsonify({"error":"invalid_currency"}), 400
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                excavation_ensure(cursor)
                score = excavation_read_score(cursor, user_id, currency)
                cursor.execute("SELECT state FROM web_excavation_state WHERE user_id=%s AND currency=%s",
                               (user_id, currency))
                row = cursor.fetchone()
                state = row[0] if row else None
                if isinstance(state, str):
                    state = json.loads(state)
                if not excavation_state_is_current(state):
                    # Migrate the old 7x7/chest layout to the 7x35 solid-rock field.
                    state = excavation_new_state()
                state = excavation_ensure_chests(state)
                cursor.execute("""
                    INSERT INTO web_excavation_state(user_id,currency,state)
                    VALUES(%s,%s,%s::jsonb)
                    ON CONFLICT(user_id,currency) DO UPDATE
                    SET state=EXCLUDED.state, updated_at=NOW()
                """, (user_id, currency, json.dumps(state, ensure_ascii=False)))
            connection.commit()
        return jsonify({"balance":score, "currency":currency, "state":state})
    except Exception:
        app.logger.exception("Excavation state failed")
        return jsonify({"error":"state_unavailable"}), 503

@app.post("/api/excavation/spin")
def api_excavation_spin():
    user = session.get("user")
    if not user:
        return jsonify({"error":"login_required"}), 401
    data = request.get_json(silent=True) or {}
    currency = data.get("currency")
    try:
        bet = int(data.get("bet"))
    except (TypeError, ValueError):
        return jsonify({"error":"invalid_bet"}), 400
    if currency not in ("$", "OWO") or bet < 1 or bet > 1000000:
        return jsonify({"error":"invalid_request","message":"通貨またはBETを確認してね。"}), 400
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                excavation_ensure(cursor)
                score = excavation_read_score(cursor, user_id, currency, lock=True)
                cursor.execute("""
                    SELECT state FROM web_excavation_state
                    WHERE user_id=%s AND currency=%s FOR UPDATE
                """, (user_id, currency))
                row = cursor.fetchone()
                if row:
                    state = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                else:
                    state = None
                if not excavation_state_is_current(state):
                    state = excavation_new_state()
                state = excavation_ensure_chests(state)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error":"insufficient_balance","message":"選択中の通貨の残高が足りません。"}), 400

                score -= bet
                import random
                reels = [[random.choice(EXCAVATION_SYMBOLS) for _ in range(7)] for _ in range(3)]
                # Every visible pickaxe is an individual mining trigger.
                # Do not require a horizontal three-of-a-kind: the pickaxe itself
                # must fall from its exact reel cell into the matching rock column.
                matches = [
                    {"row": y, "col": col, "symbol": reels[y][col]}
                    for y in range(3)
                    for col in range(7)
                    if reels[y][col]["name"] == "PICKAXE"
                ]

                attacks = []
                for col in sorted({m["col"] for m in matches}):
                    column_matches = [m for m in matches if m["col"] == col]
                    symbol = column_matches[0]["symbol"]
                    # Multiple pickaxes in one lane stack their mining power.
                    power = max(1, sum(int(m["symbol"]["power"]) for m in column_matches))
                    # Each reel lane mines downward through its own 35-cell column.
                    # Mine upward from the chest: hit the lowest remaining rock first.
                    targets = sorted(
                        [b for b in state["blocks"] if b["alive"] and b["x"] == col],
                        key=lambda b: b["y"], reverse=True
                    )
                    if not targets:
                        # The chest is protected by the final rock in THIS column.
                        # It becomes hittable as soon as that column's bottom rock
                        # has been removed; other columns may still contain rocks.
                        # An attack that breaks the final rock does not spill through
                        # to the chest in the same hit: the next pickaxe reaches it.
                        chest_name = "blue" if col <= 1 else ("red" if col <= 4 else "yellow")
                        chest = state["chests"][chest_name]
                        before_hp = int(chest["hp"])
                        chest["hp"] = max(0, before_hp - power)
                        if chest["hp"] <= 0 and chest_name not in state["opened"]:
                            state["opened"].append(chest_name)
                        source_match = next((m for m in column_matches), None)
                        attacks.append({
                            "column": col,
                            "source_row": source_match["row"] if source_match else 1,
                            "symbol": symbol["icon"],
                            "power": power, "removed": [], "chest": chest_name,
                            "chest_hp": chest["hp"], "chest_max_hp": chest["max_hp"],
                            "chest_damage": before_hp - chest["hp"],
                            "broken": chest["hp"] <= 0, "reward": 0
                        })
                        continue
                    removed = targets[:power]
                    for block in removed:
                        block["hp"] = 0
                        block["alive"] = False
                    remaining_in_column = sum(
                        1 for b in state["blocks"] if b["alive"] and b["x"] == col
                    )
                    source_match = next((m for m in matches if m["col"] == col), None)
                    attacks.append({
                        "column": col, "source_row": source_match["row"] if source_match else 1,
                        "symbol": symbol["icon"],
                        "target": removed[0]["id"], "power": power,
                        "removed": [b["id"] for b in removed],
                        "remaining_in_sector": remaining_in_column,
                        "broken": True, "reward": 0
                    })
                state["spins"] = int(state.get("spins",0)) + 1
                state["jpc"] = False
                cursor.execute("""
                    INSERT INTO web_excavation_state(user_id,currency,state)
                    VALUES(%s,%s,%s::jsonb)
                    ON CONFLICT(user_id,currency) DO UPDATE
                    SET state=EXCLUDED.state, updated_at=NOW()
                """, (user_id, currency, json.dumps(state, ensure_ascii=False)))
                excavation_write_score(cursor, user_id, currency, score)
                record_web_game_activity(cursor, user, 'EXCAVATION', currency, bet, 0, -bet)
            connection.commit()
        return jsonify({"ok":True,"currency":currency,"balance":score,
                        "reels":[[s["icon"] for s in row] for row in reels],
                        "matches":matches,"attacks":attacks,"state":state})
    except Exception:
        app.logger.exception("Excavation spin failed")
        return jsonify({"error":"spin_failed","message":"処理に失敗しました。残高を確認してね。"}), 503

@app.post("/api/excavation/reset")
def api_excavation_reset():
    user = session.get("user")
    if not user:
        return jsonify({"error":"login_required"}), 401
    data = request.get_json(silent=True) or {}
    currency = data.get("currency")
    if currency not in ("$", "OWO"):
        return jsonify({"error":"invalid_currency"}), 400
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                excavation_ensure(cursor)
                state = excavation_new_state()
                cursor.execute("""
                    INSERT INTO web_excavation_state(user_id,currency,state)
                    VALUES(%s,%s,%s::jsonb)
                    ON CONFLICT(user_id,currency) DO UPDATE
                    SET state=EXCLUDED.state, updated_at=NOW()
                """, (user_id,currency,json.dumps(state,ensure_ascii=False)))
                score = excavation_read_score(cursor,user_id,currency)
            connection.commit()
        return jsonify({"ok":True,"balance":score,"currency":currency,"state":state})
    except Exception:
        app.logger.exception("Excavation reset failed")
        return jsonify({"error":"reset_failed"}), 503


def plinko_multiplier_row(rows, risk):
    """Match the exact 8-16 row payout tables and 95.5% calibration shown in plinko.html."""
    import math

    base_multipliers = {
        "low": {
            8: [5.6, 2.1, 1.1, 1, 0.5, 1, 1.1, 2.1, 5.6],
            9: [5.6, 2, 1.6, 1, 0.7, 0.7, 1, 1.6, 2, 5.6],
            10: [8.9, 3, 1.4, 1.1, 1, 0.5, 1, 1.1, 1.4, 3, 8.9],
            11: [8.4, 3, 1.9, 1.3, 1, 0.7, 0.7, 1, 1.3, 1.9, 3, 8.4],
            12: [10, 3, 1.6, 1.4, 1.1, 1, 0.5, 1, 1.1, 1.4, 1.6, 3, 10],
            13: [8.1, 4, 3, 1.9, 1.2, 0.9, 0.7, 0.7, 0.9, 1.2, 1.9, 3, 4, 8.1],
            14: [7.1, 4, 1.9, 1.4, 1.3, 1.1, 1, 0.5, 1, 1.1, 1.3, 1.4, 1.9, 4, 7.1],
            15: [15, 8, 3, 2, 1.5, 1.1, 1, 0.7, 0.7, 1, 1.1, 1.5, 2, 3, 8, 15],
            16: [16, 9, 2, 1.4, 1.4, 1.2, 1.1, 1, 0.5, 1, 1.1, 1.2, 1.4, 1.4, 2, 9, 16],
        },
        "medium": {
            8: [13, 3, 1.3, 0.7, 0.4, 0.7, 1.3, 3, 13],
            9: [18, 4, 1.7, 0.9, 0.5, 0.5, 0.9, 1.7, 4, 18],
            10: [22, 5, 2, 1.4, 0.6, 0.4, 0.6, 1.4, 2, 5, 22],
            11: [24, 6, 3, 1.8, 0.7, 0.5, 0.5, 0.7, 1.8, 3, 6, 24],
            12: [33, 11, 4, 2, 1.1, 0.6, 0.3, 0.6, 1.1, 2, 4, 11, 33],
            13: [43, 13, 6, 3, 1.3, 0.7, 0.4, 0.4, 0.7, 1.3, 3, 6, 13, 43],
            14: [58, 15, 7, 4, 1.9, 1, 0.5, 0.2, 0.5, 1, 1.9, 4, 7, 15, 58],
            15: [88, 18, 11, 5, 3, 1.3, 0.5, 0.3, 0.3, 0.5, 1.3, 3, 5, 11, 18, 88],
            16: [110, 41, 10, 5, 3, 1.5, 1, 0.5, 0.3, 0.5, 1, 1.5, 3, 5, 10, 41, 110],
        },
        "high": {
            8: [29, 4, 1.5, 0.3, 0.2, 0.3, 1.5, 4, 29],
            9: [43, 7, 2, 0.6, 0.2, 0.2, 0.6, 2, 7, 43],
            10: [76, 10, 3, 0.9, 0.3, 0.2, 0.3, 0.9, 3, 10, 76],
            11: [120, 14, 5.2, 1.4, 0.4, 0.2, 0.2, 0.4, 1.4, 5.2, 14, 120],
            12: [170, 24, 8.1, 2, 0.7, 0.2, 0.2, 0.2, 0.7, 2, 8.1, 24, 170],
            13: [260, 37, 11, 4, 1, 0.2, 0.2, 0.2, 0.2, 1, 4, 11, 37, 260],
            14: [420, 56, 18, 5, 1.9, 0.3, 0.2, 0.2, 0.2, 0.3, 1.9, 5, 18, 56, 420],
            15: [620, 83, 27, 8, 3, 0.5, 0.2, 0.2, 0.2, 0.2, 0.5, 3, 8, 27, 83, 620],
            16: [1000, 130, 26, 9, 4, 2, 0.2, 0.2, 0.2, 0.2, 0.2, 2, 4, 9, 26, 130, 1000],
        },
    }

    risk = str(risk).lower()
    risk = {"med": "medium", "mid": "medium", "normal": "medium"}.get(risk, risk)
    if risk not in base_multipliers:
        risk = "medium"
    rows = max(8, min(16, int(rows)))
    base = base_multipliers[risk][rows]

    # Use the multiplier table exactly as defined; never apply automatic RTP scaling.
    return list(base)


@app.post("/api/plinko/play")
def api_plinko_play():
    """Reserve a Plinko bet and return a server-authoritative path; do not settle yet."""
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"error": "csrf_failed"}), 403
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503

    data = request.get_json(silent=True) or {}
    try:
        raw_bet = data.get("bet", 100)
        if isinstance(raw_bet, str):
            raw_bet = raw_bet.replace(",", "").replace("OWO", "").strip()
        numeric_bet = float(raw_bet)
        if not math.isfinite(numeric_bet) or not numeric_bet.is_integer():
            raise ValueError
        bet = int(numeric_bet)
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_bet", "message": "BETは1〜1,000,000の整数で入力してください。"}), 400
    if bet < 1 or bet > 1000000:
        return jsonify({"error": "invalid_bet", "message": "BETは1〜1,000,000の範囲で入力してください。"}), 400

    try:
        rows = max(8, min(16, int(float(data.get("rows", 12)))))
    except (TypeError, ValueError, OverflowError):
        rows = 12
    risk = str(data.get("risk", "med") or "med").strip().lower()
    risk = {"medium": "med", "mid": "med", "normal": "med", "": "med"}.get(risk, risk)
    if risk not in ("low", "med", "high"):
        risk = "med"

    user_id = str(user.get("id") or "")
    if not user_id:
        return jsonify({"error": "login_required"}), 401
    steps = [1 if secrets.randbelow(2) else 0 for _ in range(rows)]
    pocket = sum(steps)
    multiplier = plinko_multiplier_row(rows, risk)[pocket]
    payout = int(math.floor(bet * multiplier + 0.5))
    round_id = secrets.token_urlsafe(24)

    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_plinko_pending_rounds (
                        round_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        bet BIGINT NOT NULL,
                        rows INTEGER NOT NULL,
                        risk TEXT NOT NULL,
                        steps JSONB NOT NULL,
                        pocket INTEGER NOT NULL,
                        multiplier NUMERIC(12,4) NOT NULL,
                        payout BIGINT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        settled_at TIMESTAMPTZ
                    )
                """)
                cursor.execute(
                    "INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,0) "
                    "ON CONFLICT (user_id) DO NOTHING", (user_id,))
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                current = int(cursor.fetchone()[0] or 0)
                if current < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance",
                                    "balance": current, "available_balance": current,
                                    "message": f"OWOスコアが不足しています。現在の残高: {current:,} OWO"}), 400
                cursor.execute("""
                    INSERT INTO web_plinko_pending_rounds
                    (round_id,user_id,bet,rows,risk,steps,pocket,multiplier,payout)
                    VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s)
                """, (round_id, user_id, bet, rows, risk, json.dumps(steps), pocket, multiplier, payout))
                new_balance = current - bet
                cursor.execute("UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
                               (new_balance, user_id))
            connection.commit()
        invalidate_owo_balance_cache()
        return jsonify({
            "ok": True, "round_id": round_id, "bet": bet, "rows": rows, "risk": risk,
            "steps": steps, "pocket": pocket, "multiplier": multiplier, "payout": payout,
            "balance": new_balance, "serverConfirmed": True
        })
    except Exception:
        app.logger.exception("Plinko round reservation failed")
        return jsonify({"ok": False, "error": "play_failed",
                        "message": "ラウンド予約に失敗しました。BETは確定していません。"}), 503


@app.post("/api/plinko/cancel")
def api_plinko_cancel():
    """Cancel in-flight Plinko rounds on page refresh/close and release reservations."""
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    token = session.get("csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token") or data.get("csrf_token")
    if not token or supplied_token != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    round_ids = data.get("round_ids") or []
    if not isinstance(round_ids, list):
        return jsonify({"ok": False, "error": "invalid_round_ids"}), 400
    round_ids = [str(value)[:128] for value in round_ids[:50] if value]
    if not round_ids or not DATABASE_URL:
        return jsonify({"ok": True, "cancelled": 0})
    user_id = str(user.get("id") or "")
    try:
        with db_connection(DATABASE_URL, connect_timeout=3) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT COALESCE(SUM(bet),0) FROM web_plinko_pending_rounds
                    WHERE user_id=%s AND round_id = ANY(%s) AND status='pending'
                """, (user_id, round_ids))
                refund = int(cursor.fetchone()[0] or 0)
                cursor.execute("""
                    UPDATE web_plinko_pending_rounds
                    SET status='cancelled', settled_at=NOW()
                    WHERE user_id=%s AND round_id = ANY(%s) AND status='pending'
                """, (user_id, round_ids))
                cancelled = cursor.rowcount
                if refund:
                    cursor.execute("UPDATE web_owo_balances SET balance=balance+%s,updated_at=NOW() WHERE user_id=%s",
                                   (refund, user_id))
            connection.commit()
        if refund:
            invalidate_owo_balance_cache()
        return jsonify({"ok": True, "cancelled": int(cancelled or 0)})
    except Exception:
        app.logger.exception("Plinko cancellation failed")
        return jsonify({"ok": False, "error": "cancel_failed"}), 503


@app.post("/api/plinko/settle")
def api_plinko_settle():
    """Compare the landed pocket with the server result and settle exactly once."""
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503

    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    try:
        landed_pocket = int(data.get("pocket"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_pocket"}), 400
    if not round_id or len(round_id) > 128:
        return jsonify({"ok": False, "error": "invalid_round"}), 400

    user_id = str(user.get("id") or "")
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                balance_row = cursor.fetchone()
                current = int(balance_row[0] or 0) if balance_row else 0
                cursor.execute("""
                    SELECT bet,pocket,multiplier,payout,status
                    FROM web_plinko_pending_rounds
                    WHERE round_id=%s AND user_id=%s FOR UPDATE
                """, (round_id, user_id))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "round_not_found"}), 404
                bet, server_pocket, multiplier, payout, status = row
                bet, server_pocket, payout = int(bet), int(server_pocket), int(payout)
                if status != "pending":
                    connection.commit()
                    return jsonify({"ok": True, "matched": status == "settled",
                                    "status": status, "balance": current,
                                    "payout": payout if status == "settled" else 0,
                                    "refund_bet": status == "mismatch"})
                matched = landed_pocket == server_pocket
                if matched:
                    new_balance = current + payout
                    cursor.execute("UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
                                   (new_balance, user_id))
                    record_web_game_activity(cursor, user, "PLINKO", "OWO", bet, payout, payout - bet)
                    final_status = "settled"
                else:
                    new_balance = current + bet
                    cursor.execute("UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
                                   (new_balance, user_id))
                    final_status = "mismatch"
                cursor.execute("""
                    UPDATE web_plinko_pending_rounds
                    SET status=%s,settled_at=NOW()
                    WHERE round_id=%s AND user_id=%s AND status='pending'
                """, (final_status, round_id, user_id))
            connection.commit()
        invalidate_owo_balance_cache()
        if matched and payout > bet:
            queue_web_win_log(user, "PLINKO", bet, payout, "OWO")
        if not matched:
            queue_plinko_integrity_alert(user, round_id, "landing pocket did not match server result", bet=bet, landed_pocket=landed_pocket, server_pocket=server_pocket)
        return jsonify({"ok": True, "matched": matched, "status": final_status,
                        "bet": bet, "payout": payout if matched else 0,
                        "refund_bet": not matched, "balance": new_balance,
                        "server_pocket": server_pocket})
    except Exception:
        app.logger.exception("Plinko settlement failed")
        queue_plinko_integrity_alert(user, round_id, "settlement API exception; balance reconciliation required", landed_pocket=landed_pocket)
        return jsonify({"ok": False, "error": "settlement_failed",
                        "message": "精算に失敗しました。残高を再同期してください。"}), 503


@app.post("/api/plinko/local-settle")
def api_plinko_local_settle():
    """Persist a browser-calculated Plinko wallet delta. No outcome is generated or checked here."""
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503

    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    try:
        bet = int(data.get("bet"))
        payout = int(data.get("payout"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_wallet_update"}), 400
    if (not round_id or len(round_id) > 128 or bet < 1 or bet > 1000000
            or payout < 0 or payout > 10**15):
        return jsonify({"ok": False, "error": "invalid_wallet_update"}), 400

    user_id = str(user.get("id") or "")
    if not user_id:
        return jsonify({"ok": False, "error": "login_required"}), 401
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_plinko_wallet_updates (
                        round_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        bet BIGINT NOT NULL,
                        payout BIGINT NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cursor.execute(
                    "INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) "
                    "ON CONFLICT(user_id) DO NOTHING", (user_id,))
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                current = int(cursor.fetchone()[0] or 0)
                cursor.execute(
                    "SELECT payout FROM web_plinko_wallet_updates WHERE round_id=%s AND user_id=%s",
                    (round_id, user_id))
                previous = cursor.fetchone()
                if previous:
                    connection.commit()
                    return jsonify({"ok": True, "balance": current, "duplicate": True})
                if current < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance",
                                    "balance": current, "message": "OWOスコアが不足しています。"}), 400
                new_balance = current - bet + payout
                cursor.execute("""
                    INSERT INTO web_plinko_wallet_updates(round_id,user_id,bet,payout)
                    VALUES(%s,%s,%s,%s)
                """, (round_id, user_id, bet, payout))
                cursor.execute("UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
                               (new_balance, user_id))
                record_web_game_activity(cursor, user, "PLINKO", "OWO", bet, payout, payout - bet)
            connection.commit()
        invalidate_owo_balance_cache()
        if payout > bet:
            queue_web_win_log(user, "PLINKO", bet, payout, "OWO")
        return jsonify({"ok": True, "balance": new_balance})
    except Exception:
        app.logger.exception("Browser-local Plinko wallet update failed")
        return jsonify({"ok": False, "error": "wallet_update_failed",
                        "message": "OWOポイントの保存に失敗しました。残高を再同期してください。"}), 503

@app.get('/dice')
@app.get('/dice.html')
def dice_page():
    response = send_from_directory(BASE_DIR, 'dice.html')
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.post('/api/dice/play')
def api_dice_play():
    """Authenticated OWO Dice round. The server determines the result and settles atomically."""
    user = session.get("user")
    if not user or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required",
                        "message": "Discord連携が必要です。"}), 401
    # Reject cross-origin browser requests while allowing the Railway HTTPS
    # proxy to supply the external scheme.
    # Railway terminates TLS at the proxy, so request.scheme may be http
    # even when Safari's Origin is https. Compare the exact host, not scheme.
    expected_host = request.host.split(":", 1)[0].lower()
    origin = request.headers.get("Origin", "").strip()
    referer = request.headers.get("Referer", "").strip()
    origin_host = origin.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower() if origin else ""
    referer_host = referer.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower() if referer else ""
    if origin and origin_host != expected_host:
        app.logger.warning("DICE origin_rejected origin_host=%s expected_host=%s",
                           origin_host, expected_host)
        return jsonify({"ok": False, "error": "origin_failed",
                        "message": "接続元を確認できません。ページを開き直してください。"}), 403
    if not origin and referer and referer_host != expected_host:
        app.logger.warning("DICE referer_rejected referer_host=%s expected_host=%s",
                           referer_host, expected_host)
        return jsonify({"ok": False, "error": "origin_failed",
                        "message": "接続元を確認できません。ページを開き直してください。"}), 403
    app.logger.warning(
        "DICE request_received user_authenticated=%s token_present=%s session_token_present=%s origin_present=%s referer_present=%s",
        bool(user), bool(request.headers.get("X-CSRF-Token")),
        bool(session.get("csrf_token")), bool(origin), bool(referer)
    )

    supplied = request.headers.get("X-CSRF-Token", "")
    # Accept either the site's session CSRF token or a signed token issued by
    # /api/me for this authenticated user. The signed token remains verifiable
    # even if parallel requests refresh the Flask session cookie.
    session_csrf_token = str(session.get("csrf_token") or "")
    session_csrf_token_ok = bool(
        session_csrf_token and supplied and
        secrets.compare_digest(session_csrf_token, supplied)
    )
    try:
        dice_claims = DICE_CSRF_SERIALIZER.loads(supplied) if supplied else {}
    except BadSignature:
        dice_claims = {}
    signed_dice_token_ok = str(dice_claims.get("id") or "") == str(user.get("id") or "")
    if not (session_csrf_token_ok or signed_dice_token_ok):
        app.logger.warning(
            "DICE csrf_failed user_id=%s token_present=%s session_token_present=%s",
            str(user.get("id") or ""), bool(supplied), bool(session_csrf_token)
        )
        return jsonify({"ok": False, "error": "csrf_failed",
                        "message": "認証情報が一致しません。再読み込みしてください。"}), 403
    # D1 is selected by DATABASE_BACKEND=d1; the legacy Turso URL is not required.
    data = request.get_json(silent=True) or {}
    try:
        raw_bet = data.get("bet")
        if isinstance(raw_bet, bool):
            raise ValueError
        bet_value = float(raw_bet)
        target_hundredths = int(data.get("target"))
        if not math.isfinite(bet_value) or not bet_value.is_integer():
            raise ValueError
        bet = int(bet_value)
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_parameters",
                        "message": "BETとターゲットを確認してください。"}), 400
    if bet < 1 or bet > 1_000_000 or target_hundredths < 200 or target_hundredths > 9800:
        return jsonify({"ok": False, "error": "invalid_parameters",
                        "message": "BETは1〜1,000,000 OWO、ターゲットは2〜98で指定してください。"}), 400

    is_roll_over = data.get("is_roll_over", True) is True
    roll_hundredths = secrets.randbelow(10000)
    won = roll_hundredths > target_hundredths if is_roll_over else roll_hundredths < target_hundredths
    roll = roll_hundredths / 100.0
    win_chance = ((9999 - target_hundredths) if is_roll_over else target_hundredths) / 10000.0
    multiplier = 0.98 / win_chance
    payout = int(math.floor(bet * multiplier)) if won else 0
    user_id = str(user["id"])

    try:
        # Use RETURNING as the authoritative update result; affected-row metadata
        # is not consistently exposed by every D1 HTTP adapter response.
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO web_owo_balances (user_id, balance) "
                    "VALUES (%s, 0) ON CONFLICT (user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute(
                    "UPDATE web_owo_balances "
                    "SET balance = balance - %s + %s, updated_at = CURRENT_TIMESTAMP "
                    "WHERE user_id = %s AND balance >= %s RETURNING balance",
                    (bet, payout, user_id, bet),
                )
                row = cursor.fetchone()
                if row is None:
                    cursor.execute(
                        "SELECT balance FROM web_owo_balances WHERE user_id = %s",
                        (user_id,),
                    )
                    balance_row = cursor.fetchone()
                    current_balance = int(balance_row[0] or 0) if balance_row else 0
                    return jsonify({
                        "ok": False, "error": "insufficient_balance",
                        "balance": current_balance,
                        "message": "OWOスコアが不足しています。",
                    }), 400
                new_balance = int(row[0] or 0)

        invalidate_owo_balance_cache()
        # Activity feed is auxiliary and must not invalidate a settled game.
        try:
            with db_connection(DATABASE_URL, connect_timeout=8) as connection:
                with connection.cursor() as cursor:
                    record_web_game_activity(cursor, user, "DICE", "OWO", bet, payout, payout - bet)
        except Exception:
            app.logger.exception("Dice activity logging failed after successful settlement")
        if payout > bet:
            queue_web_win_log(user, "DICE", bet, payout, "OWO")
        return jsonify({
            "ok": True, "currency": "OWO", "bet": bet, "roll": roll,
            "target": target_hundredths / 100.0, "is_roll_over": is_roll_over,
            "win": won, "multiplier": round(multiplier, 6), "payout": payout,
            "net": payout - bet, "balance": new_balance,
        })
    except Exception as exc:
        app.logger.exception("Dice OWO settlement failed")
        return jsonify({"ok": False, "error": "dice_play_failed",
                        "message": "DICE精算に失敗しました。管理ログを確認してください。",
                        "detail": str(exc)[:300]}), 503

@app.post('/api/dice/free-play')
def api_dice_free_play():
    """Free-play Dice round. No login, OWO balance, database, or payout."""
    data = request.get_json(silent=True) or {}
    try:
        raw_bet = data.get('bet')
        if isinstance(raw_bet, bool):
            raise ValueError('invalid bet')
        bet_value = float(raw_bet)
        if not math.isfinite(bet_value) or not bet_value.is_integer():
            raise ValueError('bet must be an integer')
        bet = int(bet_value)
        target_hundredths = int(data.get('target'))
    except (TypeError, ValueError, OverflowError):
        return jsonify({'ok': False, 'error': 'invalid_parameters', 'message': 'BETとターゲットを確認してください。'}), 400
    if bet < 1 or bet > 1000000 or target_hundredths < 200 or target_hundredths > 9800:
        return jsonify({'ok': False, 'error': 'invalid_parameters', 'message': 'BETは1〜1,000,000 OWO、ターゲットは2〜98で指定してください。'}), 400
    is_roll_over = bool(data.get('is_roll_over', True))
    roll_hundredths = secrets.randbelow(10000)
    won = roll_hundredths > target_hundredths if is_roll_over else roll_hundredths < target_hundredths
    roll = roll_hundredths / 100.0
    win_chance = ((9999 - target_hundredths) if is_roll_over else target_hundredths) / 10000.0
    multiplier = round(0.98 / win_chance, 4)
    payout = int(math.floor(bet * multiplier)) if won else 0
    return jsonify({'ok': True, 'free_play': True, 'bet': bet, 'roll': roll,
                    'target': target_hundredths / 100.0, 'is_roll_over': is_roll_over,
                    'win': won, 'multiplier': round(multiplier, 6), 'payout': payout,
                    'net': payout - bet})

@app.get('/api/win-feed/stream')
def api_win_feed_stream():
    """Refresh the feed periodically; Turso/libSQL does not support LISTEN/NOTIFY."""
    if not DATABASE_URL:
        return Response('event: refresh\\ndata: {}\\n\\n', mimetype='text/event-stream')

    @stream_with_context
    def events():
        last_activity_id = None
        while True:
            try:
                with db_connection(read_only=True) as conn:
                    with conn.cursor() as cur:
                        cur.execute("SELECT COALESCE(MAX(activity_id), 0) FROM web_game_activity")
                        row = cur.fetchone()
                        current_id = int(row[0] or 0) if row else 0
                if current_id != last_activity_id:
                    yield 'event: refresh\\ndata: {}\\n\\n'
                    last_activity_id = current_id
                else:
                    yield ': keep-alive\\n\\n'
            except GeneratorExit:
                raise
            except Exception:
                app.logger.exception('Win feed polling stream failed')
                yield 'event: refresh\\ndata: {}\\n\\n'
            time.sleep(3)

    return Response(events(), mimetype='text/event-stream',
                    headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no','Connection':'keep-alive'})

@app.get('/api/win-feed')
def api_win_feed():
    if not DATABASE_URL:
        return jsonify({'entries': []})
    try:
        limit = max(1, min(100, int(request.args.get('limit', '20'))))
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS activity_id BIGSERIAL")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS user_id TEXT NOT NULL DEFAULT ''")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS display_name TEXT NOT NULL DEFAULT 'Player'")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS game_name TEXT NOT NULL DEFAULT 'GAME'")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'OWO'")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS bet BIGINT NOT NULL DEFAULT 0")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS win_amount BIGINT NOT NULL DEFAULT 0")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS net_result BIGINT NOT NULL DEFAULT 0")
                cursor.execute("ALTER TABLE web_game_activity ADD COLUMN IF NOT EXISTS created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()")
                cursor.execute("""
                    SELECT display_name, game_name, currency, bet, win_amount, created_at, net_result
                    FROM web_game_activity
                    WHERE currency = 'OWO'
                    ORDER BY created_at DESC, activity_id DESC
                    LIMIT %s
                """, (limit,))
                rows = cursor.fetchall()
        return jsonify({'entries': [
            {'display_name': x[0], 'game': x[1], 'currency': x[2],
             'bet': int(x[3]), 'win_amount': int(x[4]),
             'created_at': x[5].isoformat(), 'net_result': int(x[6])}
            for x in rows
        ]})
    except Exception:
        app.logger.exception('Could not load win feed')
        return jsonify({'error': 'win_feed_unavailable'}), 503


@app.get("/health")
def health():
    return jsonify({"ok": True})


@app.get("/login")
def login():
    if not configured():
        return "Discordログインの環境変数が未設定です。RenderのEnvironmentを確認してください。", 503
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    session["welcome_bonus_campaign"] = request.args.get("campaign") == "welcome2026"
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
        welcome_campaign = bool(session.get("welcome_bonus_campaign"))
        session.clear()
        session.permanent = True
        session["user"] = {
            "id": user_id,
            "username": user.get("username", "Discord User"),
            "display_name": user.get("global_name") or user.get("username", "Discord User"),
            "avatar": avatar,
            # Discord's verified primary_guild metadata indicates whether a server tag is enabled.
            "server_tag_enabled": bool((user.get("primary_guild") or {}).get("identity_enabled")),
            "server_tag_guild_id": str((user.get("primary_guild") or {}).get("identity_guild_id") or ""),
            "server_tag": str((user.get("primary_guild") or {}).get("tag") or ""),
        }
        # Grant the one-time welcome score only after login started from the welcome campaign page.
        if welcome_campaign:
            with connect() as bonus_conn:
                with bonus_conn.cursor() as bonus_cur:
                    bonus_cur.execute("""
                        CREATE TABLE IF NOT EXISTS web_welcome_bonus (
                            user_id TEXT PRIMARY KEY,
                            amount BIGINT NOT NULL DEFAULT 10000000,
                            wagered BIGINT NOT NULL DEFAULT 0,
                            granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                        )
                    """)
                    bonus_cur.execute("SELECT 1 FROM web_owo_balances WHERE user_id=%s", (user_id,))
                    existing_wallet = bonus_cur.fetchone()
                    if not existing_wallet:
                        bonus_cur.execute("""
                            INSERT INTO web_welcome_bonus (user_id, amount, wagered)
                            VALUES (%s, 10000000, 0)
                            ON CONFLICT (user_id) DO NOTHING
                            RETURNING user_id
                        """, (user_id,))
                        if bonus_cur.fetchone():
                            bonus_cur.execute("""
                                INSERT INTO web_owo_balances (user_id, balance)
                                VALUES (%s, 10000000)
                                ON CONFLICT (user_id) DO UPDATE
                                SET balance=web_owo_balances.balance+10000000,
                                    updated_at=NOW()
                            """, (user_id,))
                            invalidate_owo_balance_cache()
        return redirect("/")
    except (HTTPError, URLError, KeyError, ValueError, TimeoutError):
        app.logger.exception("Discord OAuth callback failed")
        return "Discord認証に失敗しました。もう一度ログインしてください。", 502


@app.get("/api/rewards/state")
def api_rewards_state():
    user_id=rewards_require_user()
    if not user_id:
        return jsonify({"error":"login_required","message":"Discordでログインしてください。"}),401
    today=rewards_today()
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                score=excavation_read_score(cursor,user_id,"OWO")
                cursor.execute("SELECT reward_date FROM web_daily_reward_claims WHERE user_id=%s",(user_id,))
                claimed={row[0].isoformat() for row in cursor.fetchall()}
                cursor.execute("""
                    SELECT chest_type,COUNT(*) FROM web_reward_chests
                    WHERE user_id=%s AND opened_at IS NULL GROUP BY chest_type
                """,(user_id,))
                chest_counts={row[0]:int(row[1]) for row in cursor.fetchall()}
        days=[]
        for day, reward in REWARD_DAYS.items():
            reward_date=_date(2026,12,day)
            days.append({"day":day,"date":reward_date.isoformat(),"label":reward["label"],
                         "chest":bool(reward.get("chest")),"claimed":reward_date.isoformat() in claimed})
        chests=[{"type":kind,"count":count} for kind,count in chest_counts.items() if count]
        return jsonify({"today":today.isoformat(),"balance":score,"days":days,"chests":chests,
                        "today_available":REWARD_START<=today<=REWARD_END,
                        "today_claimed":today.isoformat() in claimed})
    except Exception:
        app.logger.exception("Daily rewards state failed")
        return jsonify({"error":"rewards_unavailable","message":"ログインボーナスを取得できませんでした。"}),503

@app.post("/api/rewards/claim")
def api_rewards_claim():
    user_id=rewards_require_user()
    if not user_id:
        return jsonify({"ok":False,"error":"login_required","message":"Discordでログインしてください。"}),401
    if not rewards_check_csrf():
        return jsonify({"ok":False,"error":"csrf_failed","message":"ページを再読み込みしてください。"}),403
    today=rewards_today()
    if not REWARD_START<=today<=REWARD_END:
        return jsonify({"ok":False,"error":"outside_event","message":"ログインボーナスの開催期間外です。"}),400
    reward=REWARD_DAYS[today.day]
    score=int(reward.get("score",0))
    chest=reward.get("chest")
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(user_id,))
                cursor.execute("SELECT 1 FROM web_daily_reward_claims WHERE user_id=%s AND reward_date=%s FOR UPDATE",(user_id,today))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"ok":False,"error":"already_claimed","message":"今日は受取済みです。"}),409
                score=excavation_read_score(cursor,user_id,"OWO",lock=True)
                if score:
                    score+=score
                    excavation_write_score(cursor,user_id,"OWO",score)
                if chest:
                    cursor.execute("INSERT INTO web_reward_chests(user_id,chest_type,claimed_date) VALUES(%s,%s,%s)",(user_id,chest,today))
                cursor.execute("INSERT INTO web_daily_reward_claims(user_id,reward_date,score_amount,chest_type) VALUES(%s,%s,%s,%s)",(user_id,today,score,chest))
            connection.commit()
        return jsonify({"ok":True,"score":score,"chest":chest,"balance":score,
                        "message":(f"{score:,} OWOを受け取りました。" if score else "宝箱を獲得しました。")+
                                  (f" {chest} chestも追加！" if chest else "")})
    except Exception:
        app.logger.exception("Daily rewards claim failed")
        return jsonify({"ok":False,"error":"claim_failed","message":"受取処理に失敗しました。"}),503

@app.post("/api/rewards/open-chest")
def api_rewards_open_chest():
    user_id=rewards_require_user()
    if not user_id:
        return jsonify({"ok":False,"error":"login_required","message":"Discordでログインしてください。"}),401
    if not rewards_check_csrf():
        return jsonify({"ok":False,"error":"csrf_failed","message":"ページを再読み込みしてください。"}),403
    data=request.get_json(silent=True) or {}
    chest_type=str(data.get("type") or "")
    if chest_type not in CHEST_PAYOUTS:
        return jsonify({"ok":False,"error":"invalid_chest","message":"宝箱の種類が不正です。"}),400
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(user_id,))
                cursor.execute("""
                    SELECT chest_id FROM web_reward_chests
                    WHERE user_id=%s AND chest_type=%s AND opened_at IS NULL
                    ORDER BY chest_id LIMIT 1 FOR UPDATE
                """,(user_id,chest_type))
                row=cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok":False,"error":"no_chest","message":"その宝箱を持っていません。"}),404
                low,high=CHEST_PAYOUTS[chest_type]
                payout=low+secrets.randbelow(high-low+1)
                score=excavation_read_score(cursor,user_id,"OWO",lock=True)+payout
                excavation_write_score(cursor,user_id,"OWO",score)
                cursor.execute("UPDATE web_reward_chests SET opened_at=NOW(),payout=%s WHERE chest_id=%s",(payout,int(row[0])))
            connection.commit()
        return jsonify({"ok":True,"payout":payout,"balance":score})
    except Exception:
        app.logger.exception("Daily reward chest opening failed")
        return jsonify({"ok":False,"error":"open_failed","message":"宝箱を開けられませんでした。"}),503


@app.post("/api/royal-jewel-blast/spin")
def api_royal_jewel_blast_spin():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    bet = 250
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (user_id,))
                score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance",
                                    "balance": score}), 400
                new_score = score - bet
                excavation_write_score(cursor, user_id, "OWO", new_score)
                verified_score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                if verified_score != new_score:
                    connection.rollback()
                    app.logger.error("Royal Jewel Blast debit mismatch user=%s expected=%s actual=%s",
                                     user_id, new_score, verified_score)
                    return jsonify({"ok": False, "error": "debit_failed"}), 503
            connection.commit()
        return jsonify({"ok": True, "bet": bet, "currency": "OWO",
                        "balance": verified_score})
    except Exception:
        app.logger.exception("Royal Jewel Blast spin debit failed")
        return jsonify({"ok": False, "error": "spin_debit_failed"}), 503


@app.post("/api/royal-jewel-blast/log-win")
def api_royal_jewel_blast_log_win():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    try:
        data = request.get_json(silent=True) or {}
        bet = int(data.get("bet", 0))
        payout = int(data.get("payout", 0))
        if bet <= 0 or payout <= bet or payout > 10**12:
            return jsonify({"ok": True, "logged": False})
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                record_web_game_activity(
                    cursor, user, "ROYAL JEWEL BLAST", "OWO",
                    bet, payout, payout - bet
                )
            connection.commit()
        queue_web_win_log(user, "ROYAL JEWEL BLAST", bet, payout, "OWO")
        discord_channels_sent = 0
        return jsonify({"ok": True, "logged": True, "discord_channels_sent": discord_channels_sent})
    except Exception:
        app.logger.exception("Royal Jewel Blast win feed logging failed")
        return jsonify({"ok": False, "error": "win_log_failed"}), 503


@app.post("/api/presence")
def api_presence():
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    user = session.get("user")
    try:
        ensure_presence_table()
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                            (visitor_id, user_id, username, display_name, avatar, authenticated, last_seen, game_name)
                        VALUES (%s, %s, %s, %s, %s, TRUE, NOW(), %s)
                        ON CONFLICT (visitor_id) DO UPDATE SET
                            user_id = EXCLUDED.user_id, username = EXCLUDED.username,
                            display_name = EXCLUDED.display_name, avatar = EXCLUDED.avatar,
                            authenticated = TRUE, last_seen = NOW(),
                            game_name = EXCLUDED.game_name
                    """, (visitor_id, user["id"], user.get("username"),
                          user.get("display_name") or user.get("username") or "Discord User",
                          user.get("avatar"), str(request.json.get("game") or "ホーム")[:40]))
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
        with db_connection(DATABASE_URL, connect_timeout=8, read_only=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT display_name, username, avatar, authenticated, game_name
                    FROM web_presence
                    WHERE authenticated = TRUE
                      AND last_seen >= NOW() - (%s * INTERVAL '1 second')
                    ORDER BY last_seen DESC
                """, (PRESENCE_ACTIVE_SECONDS,))
                rows = cursor.fetchall()
        users = [{"display_name": r[0], "username": r[1], "avatar": r[2], "authenticated": bool(r[3]), "game": r[4] or "ホーム"} for r in rows]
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                    SELECT s.user_id,
                           (SELECT display_name FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           (SELECT username FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           (SELECT avatar FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           COUNT(*), MIN(s.first_seen), MAX(s.last_seen)
                    FROM web_visit_sessions s
                    GROUP BY s.user_id
                    ORDER BY MAX(s.last_seen) DESC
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


@app.get("/mine")
@app.get("/mine.html")
def mine_page():
    response = send_from_directory(BASE_DIR, "mine.html")
    # Mines gameplay must not be served from an old browser or proxy cache.
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


_MINE_SCHEMA_READY = False

def mine_ensure_table(cursor):
    global _MINE_SCHEMA_READY
    if _MINE_SCHEMA_READY:
        return
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_mine_rounds (
            round_id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            board_size INTEGER NOT NULL,
            bomb_count INTEGER NOT NULL,
            bet BIGINT NOT NULL,
            bomb_positions JSONB NOT NULL,
            revealed_positions JSONB NOT NULL DEFAULT '[]'::jsonb,
            status TEXT NOT NULL DEFAULT 'active',
            payout BIGINT NOT NULL DEFAULT 0,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished_at TIMESTAMPTZ
        )
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS web_mine_one_active_round
        ON web_mine_rounds(user_id, currency) WHERE status='active'
    """)
    _MINE_SCHEMA_READY = True


def mine_round_payload(row):
    if not row:
        return None
    round_id, size, bombs, bet, bomb_positions, revealed, status, payout = row
    if isinstance(bomb_positions, str):
        bomb_positions = json.loads(bomb_positions)
    if isinstance(revealed, str):
        revealed = json.loads(revealed)
    safe_count = len(revealed or [])
    total = int(size) * int(size)
    if safe_count:
        probability = 1.0
        for step in range(safe_count):
            probability *= (total - int(bombs) - step) / (total - step)
        multiplier = 0.97 / probability if probability > 0 else 0
    else:
        multiplier = 1.0
    return {
        "round_id": int(round_id), "size": int(size), "bomb_count": int(bombs),
        "bet": int(bet), "revealed": [int(x) for x in (revealed or [])],
        "status": status, "payout": int(payout or 0),
        "multiplier": float(multiplier),
        "estimated": int(int(bet) * multiplier) if safe_count else 0,
        "bombs": [int(x) for x in bomb_positions] if status != "active" else []
    }


@app.get("/api/mine/state")
def api_mine_state():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    currency = request.args.get("currency", "$")
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    try:
        # Read the balance from the exact ledger and transaction path used by
        # /api/mine/start. The cached wallet endpoint can briefly show a newer
        # replica/cache value than the transaction sees, causing false BET
        # warnings. Keep the Mines balance authoritative and consistent.
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                # Create the round table before the first state lookup. Previously
                # a first-time visitor could hit "no such table" and never load
                # the authoritative balance or recover an existing round.
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]),))
                active_round = cursor.fetchone()
                active_currency = active_round[8] if active_round else currency
                if active_currency == "OWO":
                    score = excavation_read_score(cursor, str(user["id"]), active_currency)
                else:
                    score = read_score(user["id"])
                game = mine_round_payload(active_round[:8]) if active_round else None
        return jsonify({"balance": score, "currency": active_currency, "game": game})
    except Exception:
        app.logger.exception("Mine state failed")
        return jsonify({"error": "state_unavailable"}), 503


@app.post("/api/mine/start")
def api_mine_start():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    currency = data.get("currency")
    try:
        size, bombs, bet = int(data.get("size")), int(data.get("bombs")), int(data.get("bet"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_request"}), 400
    total = size * size
    if currency not in ("$", "OWO") or size not in (3, 4, 5) or bombs < 1 or bombs >= total or bet < 1 or bet > 1000000:
        return jsonify({"error": "invalid_request", "message": "盤面・爆弾数・BETを確認してね。"}), 400
    user_id = str(user["id"])
    bomb_positions = secrets.SystemRandom().sample(range(total), bombs)
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                # Resume an already charged active round instead of attempting
                # a second INSERT that violates the one-active-round index.
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds
                    WHERE user_id=%s AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (user_id,))
                existing_round = cursor.fetchone()
                if existing_round:
                    active_currency = existing_round[8]
                    score = excavation_read_score(cursor, user_id, active_currency)
                    game = mine_round_payload(existing_round[:8])
                    return jsonify({"ok": True, "resumed": True, "balance": score, "currency": active_currency, "game": game})
                score = excavation_read_score(cursor, user_id, currency, lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りません。"}), 400
                excavation_write_score(cursor, user_id, currency, score - bet)
                cursor.execute("""
                    INSERT INTO web_mine_rounds(user_id,currency,board_size,bomb_count,bet,bomb_positions)
                    VALUES(%s,%s,%s,%s,%s,%s::jsonb)
                    RETURNING round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                """, (user_id, currency, size, bombs, bet, json.dumps(bomb_positions)))
                game = mine_round_payload(cursor.fetchone())
                score -= bet
            connection.commit()
        return jsonify({"ok": True, "balance": score, "game": game})
    except Exception as error:
        # The libSQL/Hrana adapter may wrap SQLITE_CONSTRAINT as ValueError,
        # not sqlite3.IntegrityError. Recover the already-active round after
        # the failed transaction has rolled back.
        if "UNIQUE constraint failed: web_mine_rounds.user_id" in str(error):
            try:
                with db_connection(DATABASE_URL, connect_timeout=8, read_only=True) as connection:
                    with connection.cursor() as cursor:
                        cursor.execute("""
                            SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                            FROM web_mine_rounds
                            WHERE user_id=%s AND status='active'
                            ORDER BY round_id DESC LIMIT 1
                        """, (user_id,))
                        existing_round = cursor.fetchone()
                        active_currency = existing_round[8] if existing_round else currency
                        score = excavation_read_score(cursor, user_id, active_currency)
                if existing_round:
                    return jsonify({
                        "ok": True, "resumed": True,
                        "balance": score, "currency": active_currency, "game": mine_round_payload(existing_round[:8])
                    })
            except Exception:
                app.logger.exception("Mine active-round recovery failed")
        app.logger.exception("Mine start failed")
        return jsonify({"error": "start_failed", "message": "開始に失敗しました。状態を再読み込みしてね。"}), 503


@app.post("/api/mine/reveal_batch")
def api_mine_reveal_batch():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    try:
        round_id = int(data.get("round_id"))
        raw_indexes = data.get("indices") or []
        if not isinstance(raw_indexes, list) or not raw_indexes or len(raw_indexes) > 25:
            raise ValueError("invalid indices")
        indexes = []
        for value in raw_indexes:
            index = int(value)
            if index not in indexes:
                indexes.append(index)
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_request"}), 400

    try:
        events = []
        final_score = None
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds WHERE round_id=%s AND user_id=%s FOR UPDATE
                """, (round_id, str(user["id"])))
                row = cursor.fetchone()
                if not row or row[6] != "active":
                    connection.rollback()
                    return jsonify({"error": "round_not_active", "message": "進行中のゲームがありません。"}), 409

                game = mine_round_payload(row[:8])
                bombs = [int(x) for x in (json.loads(row[4]) if isinstance(row[4], str) else row[4])]
                revealed = list(game["revealed"])
                currency = row[8]
                for index in indexes:
                    if index < 0 or index >= game["size"] ** 2:
                        connection.rollback()
                        return jsonify({"error": "invalid_index"}), 400
                    if game["status"] != "active":
                        break
                    if index in revealed:
                        continue
                    if index in bombs:
                        cursor.execute("UPDATE web_mine_rounds SET status='lost',finished_at=NOW() WHERE round_id=%s", (round_id,))
                        record_web_game_activity(cursor, user, "MINE", currency, game["bet"], 0, -game["bet"])
                        game["status"] = "lost"
                        game["bombs"] = bombs
                        event_game = dict(game)
                        events.append({"index": index, "bomb": True, "game": event_game})
                        break

                    revealed.append(index)
                    status = "won" if len(revealed) == game["size"] ** 2 - game["bomb_count"] else "active"
                    cursor.execute("""
                        UPDATE web_mine_rounds SET revealed_positions=%s::jsonb,status=%s,
                            finished_at=CASE WHEN %s='won' THEN NOW() ELSE NULL END
                        WHERE round_id=%s
                    """, (json.dumps(revealed), status, status, round_id))
                    game["revealed"] = list(revealed)
                    game["status"] = status
                    probability = 1.0
                    total = game["size"] ** 2
                    for step in range(len(revealed)):
                        probability *= (total-game["bomb_count"]-step)/(total-step)
                    if status == "won":
                        score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                        payout = int(game["bet"] * 0.97 / probability)
                        excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                        final_score = score + payout
                        cursor.execute("UPDATE web_mine_rounds SET payout=%s WHERE round_id=%s", (payout, round_id))
                        record_web_game_activity(cursor, user, "MINE", currency, game["bet"], payout, payout-game["bet"])
                        game["payout"] = payout
                        game["multiplier"] = payout / game["bet"] if game["bet"] else 0
                        game["estimated"] = payout
                    else:
                        game["multiplier"] = 0.97 / probability if probability > 0 else 0
                        game["estimated"] = int(game["bet"] * game["multiplier"])
                    events.append({"index": index, "bomb": False, "game": dict(game)})

                connection.commit()
        result = {"ok": True, "events": events}
        if final_score is not None:
            result["balance"] = final_score
        return jsonify(result)
    except Exception:
        app.logger.exception("Mine batch reveal failed")
        return jsonify({"error": "reveal_failed", "message": "マスを開けられませんでした。"}), 503


@app.post("/api/mine/reveal")
def api_mine_reveal():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    try:
        round_id, index = int(data.get("round_id")), int(data.get("index"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_request"}), 400
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds WHERE round_id=%s AND user_id=%s FOR UPDATE
                """, (round_id, str(user["id"])))
                row = cursor.fetchone()
                if not row or row[6] != "active":
                    connection.rollback()
                    return jsonify({"error": "round_not_active", "message": "進行中のゲームがありません。"}), 409
                game = mine_round_payload(row)
                if index < 0 or index >= game["size"] ** 2:
                    connection.rollback()
                    return jsonify({"error": "invalid_index"}), 400
                if index in game["revealed"]:
                    connection.rollback()
                    return jsonify({"error": "already_revealed", "message": "そのマスは開いています。"}), 409
                bombs = [int(x) for x in (json.loads(row[4]) if isinstance(row[4], str) else row[4])]
                revealed = list(game["revealed"])
                # Resolve currency from the stored round, never from client input.
                currency = row[8]
                score = None
                if index in bombs:
                    cursor.execute("UPDATE web_mine_rounds SET status='lost',finished_at=NOW() WHERE round_id=%s", (round_id,))
                    record_web_game_activity(cursor, user, "MINE", currency, game["bet"], 0, -game["bet"])
                    game["status"] = "lost"
                    game["bombs"] = bombs
                    bomb = True
                else:
                    revealed.append(index)
                    status = "won" if len(revealed) == game["size"] ** 2 - game["bomb_count"] else "active"
                    cursor.execute("""
                        UPDATE web_mine_rounds SET revealed_positions=%s::jsonb,status=%s,
                            finished_at=CASE WHEN %s='won' THEN NOW() ELSE NULL END
                        WHERE round_id=%s
                    """, (json.dumps(revealed), status, status, round_id))
                    game["revealed"] = revealed
                    game["status"] = status
                    bomb = False
                    if status == "won":
                        score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                        probability = 1.0
                        total = game["size"] ** 2
                        for step in range(len(revealed)):
                            probability *= (total-game["bomb_count"]-step)/(total-step)
                        payout = int(game["bet"] * 0.97 / probability)
                        excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                        score += payout
                        cursor.execute("UPDATE web_mine_rounds SET payout=%s WHERE round_id=%s", (payout, round_id))
                        record_web_game_activity(cursor, user, "MINE", currency, game["bet"], payout, payout-game["bet"])
                        game["payout"] = payout
                if not bomb and game["status"] == "active":
                    probability = 1.0
                    total = game["size"] ** 2
                    for step in range(len(revealed)):
                        probability *= (total-game["bomb_count"]-step)/(total-step)
                    game["multiplier"] = 0.97 / probability
                    game["estimated"] = int(game["bet"] * game["multiplier"])
                elif game["status"] == "won":
                    game["multiplier"] = game["payout"] / game["bet"] if game["bet"] else 0
                    game["estimated"] = game["payout"]
                else:
                    game["multiplier"] = 0
                    game["estimated"] = 0
                    game["bombs"] = bombs
            connection.commit()
        result = {"ok": True, "game": game, "bomb": bomb}
        if score is not None:
            result["balance"] = score
        return jsonify(result)
    except Exception:
        app.logger.exception("Mine reveal failed")
        return jsonify({"error": "reveal_failed", "message": "マスを開けられませんでした。"}), 503


@app.post("/api/mine/cashout")
def api_mine_cashout():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    data = request.get_json(silent=True) or {}
    try:
        round_id = int(data.get("round_id"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_request"}), 400
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds WHERE round_id=%s AND user_id=%s FOR UPDATE
                """, (round_id, str(user["id"])))
                row = cursor.fetchone()
                if not row or row[6] != "active" or not row[5]:
                    connection.rollback()
                    return jsonify({"error": "cannot_cashout", "message": "安全なマスを1つ以上開いてね。"}), 409
                game = mine_round_payload(row[:8])
                currency = row[8]
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                total = game["size"] ** 2
                probability = 1.0
                for step in range(len(game["revealed"])):
                    probability *= (total-game["bomb_count"]-step)/(total-step)
                payout = int(game["bet"] * 0.97 / probability)
                excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                cursor.execute("UPDATE web_mine_rounds SET status='cashed_out',payout=%s,finished_at=NOW() WHERE round_id=%s",
                               (payout, round_id))
                record_web_game_activity(cursor, user, "MINE", currency, game["bet"], payout, payout-game["bet"])
                game["status"] = "cashed_out"
                game["payout"] = payout
                game["bombs"] = [int(x) for x in (json.loads(row[4]) if isinstance(row[4], str) else row[4])]
            connection.commit()
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "game": game})
    except Exception:
        app.logger.exception("Mine cashout failed")
        return jsonify({"error": "cashout_failed", "message": "CASH OUTに失敗しました。"}), 503

@app.get("/coinflip")
@app.get("/coinflip.html")
def coinflip_page():
    # Coin Flip HTML must always be fetched fresh; the service worker no longer caches it.
    response = send_from_directory(BASE_DIR, "coinflip.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/api/coinflip/state")
def api_coinflip_state():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        user_id = str(user["id"])
        # Match the exact OWO balance source used by the global site header (/api/me).
        balance = int(read_owo_score(user_id))
        with db_connection(DATABASE_URL, connect_timeout=8, read_only=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT bet, streak, status
                    FROM web_coinflip_active_rounds
                    WHERE user_id=%s
                """, (user_id,))
                row = cursor.fetchone()
        active = None
        if row and row[2] == "active":
            active = {"bet": int(row[0]), "streak": int(row[1])}
        return jsonify({
            "ok": True, "currency": "OWO", "balance": balance,
            "active_round": active, "max_bet": 1000000
        })
    except Exception:
        app.logger.exception("Coinflip state failed")
        return jsonify({"ok": False, "error": "balance_read_failed",
                        "message": "OWO残高を取得できませんでした。再読み込みしてください。"}), 503



def coinflip_require_csrf():
    token = session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    return bool(token and supplied and secrets.compare_digest(token, supplied))


@app.post("/api/coinflip/start")
def api_coinflip_start():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not coinflip_require_csrf():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503
    data = request.get_json(silent=True) or {}
    try:
        raw_bet = data.get("bet")
        if isinstance(raw_bet, bool):
            raise ValueError
        bet_float = float(raw_bet)
        if not math.isfinite(bet_float) or not bet_float.is_integer():
            raise ValueError
        bet = int(bet_float)
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_bet", "message": "BETは整数で入力してください。"}), 400
    if bet < 1 or bet > 1000000:
        return jsonify({"ok": False, "error": "bet_limit", "message": "BETは1〜1,000,000 OWOです。"}), 400

    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_active_rounds (
                        user_id TEXT PRIMARY KEY, bet BIGINT NOT NULL,
                        streak INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("coinflip:" + user_id,))
                cursor.execute(
                    "SELECT bet, streak, status FROM web_coinflip_active_rounds WHERE user_id=%s FOR UPDATE",
                    (user_id,),
                )
                active = cursor.fetchone()
                cursor.execute(
                    "INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,0) ON CONFLICT (user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                balance = int(cursor.fetchone()[0] or 0)
                if active and active[2] == "active":
                    connection.rollback()
                    return jsonify({"ok": False, "error": "round_active",
                                    "message": "進行中のラウンドがあります。続きからプレイしてください。",
                                    "balance": balance, "bet": int(active[0]), "streak": int(active[1])}), 409
                if balance < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance",
                                    "message": "OWOスコアが足りません。", "balance": balance}), 400
                balance -= bet
                cursor.execute("UPDATE web_owo_balances SET balance=%s WHERE user_id=%s", (balance, user_id))
                cursor.execute("""
                    INSERT INTO web_coinflip_active_rounds(user_id,bet,streak,status,created_at,updated_at)
                    VALUES(%s,%s,0,'active',NOW(),NOW())
                    ON CONFLICT(user_id) DO UPDATE SET bet=EXCLUDED.bet,streak=0,status='active',
                    created_at=NOW(),updated_at=NOW()
                """, (user_id, bet))
            connection.commit()
        invalidate_owo_balance_cache()
        return jsonify({"ok": True, "balance": balance, "bet": bet, "streak": 0, "currency": "OWO"})
    except Exception:
        app.logger.exception("Coinflip start failed")
        return jsonify({"ok": False, "error": "start_failed", "message": "ベットを開始できませんでした。"}), 503


@app.post("/api/coinflip/action")
def api_coinflip_action():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not coinflip_require_csrf():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503
    data = request.get_json(silent=True) or {}
    choice = data.get("choice")
    if choice not in ("heads", "tails"):
        return jsonify({"ok": False, "error": "invalid_choice"}), 400
    user_id = str(user["id"])
    outcome = secrets.choice(("heads", "tails"))
    won = outcome == choice
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_active_rounds (
                        user_id TEXT PRIMARY KEY, bet BIGINT NOT NULL,
                        streak INTEGER NOT NULL DEFAULT 0,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cursor.execute(
                    "SELECT bet,streak,status FROM web_coinflip_active_rounds WHERE user_id=%s FOR UPDATE",
                    (user_id,),
                )
                row = cursor.fetchone()
                if not row or row[2] != "active":
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_active_round",
                                    "message": "進行中のラウンドがありません。"}), 409
                bet, streak = int(row[0]), int(row[1])
                if won:
                    streak += 1
                    cursor.execute(
                        "UPDATE web_coinflip_active_rounds SET streak=%s,updated_at=NOW() WHERE user_id=%s",
                        (streak, user_id),
                    )
                else:
                    cursor.execute(
                        "UPDATE web_coinflip_active_rounds SET status='lost',updated_at=NOW() WHERE user_id=%s",
                        (user_id,),
                    )
                    record_web_game_activity(cursor, user, "COIN FLIP", "OWO", bet, 0, -bet)
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s", (user_id,))
                balance_row = cursor.fetchone()
                balance = int(balance_row[0] or 0) if balance_row else 0
            connection.commit()
        multiplier = (0.98 * (2 ** streak)) if streak else 0.0
        return jsonify({"ok": True, "outcome": outcome, "won": won, "streak": streak,
                        "bet": bet, "multiplier": multiplier,
                        "payout_preview": int(bet * multiplier) if won else 0,
                        "balance": balance, "finished": not won})
    except Exception:
        app.logger.exception("Coinflip action failed")
        return jsonify({"ok": False, "error": "action_failed", "message": "フリップに失敗しました。"}), 503


@app.post("/api/coinflip/cashout")
def api_coinflip_cashout():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not coinflip_require_csrf():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT bet,streak,status FROM web_coinflip_active_rounds WHERE user_id=%s FOR UPDATE",
                    (user_id,),
                )
                row = cursor.fetchone()
                if not row or row[2] != "active" or int(row[1]) < 1:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "cashout_unavailable",
                                    "message": "キャッシュアウトできるラウンドがありません。"}), 409
                bet, streak = int(row[0]), int(row[1])
                multiplier = 0.98 * (2 ** streak)
                payout = int(bet * multiplier)
                cursor.execute(
                    "INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                balance = int(cursor.fetchone()[0] or 0) + payout
                cursor.execute("UPDATE web_owo_balances SET balance=%s WHERE user_id=%s", (balance, user_id))
                cursor.execute(
                    "UPDATE web_coinflip_active_rounds SET status='cashed_out',updated_at=NOW() WHERE user_id=%s",
                    (user_id,),
                )
                record_web_game_activity(cursor, user, "COIN FLIP", "OWO", bet, payout, payout - bet)
            connection.commit()
        invalidate_owo_balance_cache()
        if payout > bet:
            queue_web_win_log(user, "COIN FLIP", bet, payout, "OWO")
        return jsonify({"ok": True, "balance": balance, "bet": bet, "payout": payout,
                        "net": payout - bet, "multiplier": multiplier, "currency": "OWO"})
    except Exception:
        app.logger.exception("Coinflip cashout failed")
        return jsonify({"ok": False, "error": "cashout_failed", "message": "精算に失敗しました。"}), 503




@app.post("/logout")
def logout():
    session.clear()
    return jsonify({"ok": True})


# BLACKJACK shared seven-table presence
@app.get("/api/blackjack/tables")
def api_blackjack_tables():
    user = session.get("user")
    if not user: return jsonify({"ok": False, "error": "login_required"}), 401
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                    table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT 'Player', last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(table_id,user_id))""")
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_seen < NOW() - INTERVAL '45 seconds'")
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
    if not session.get("csrf_token") or request.headers.get("X-CSRF-Token") != session.get("csrf_token"):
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                    table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT 'Player', seat_index SMALLINT,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(table_id, user_id))""")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS seat_index SMALLINT")
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", ("blackjack-single-table",))
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (uid,))
                # This game has only one table: remove any legacy registrations on tables 2-7.
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE user_id=%s AND table_id<>1", (uid,))
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_seen < NOW() - INTERVAL '45 seconds'")
                # Rebuild the seat map so stale/legacy seat assignments cannot block the current player.
                cursor.execute("DROP INDEX IF EXISTS web_blackjack_presence_seat_uq")
                cursor.execute("""
                    WITH ranked AS (
                        SELECT user_id, ROW_NUMBER() OVER (ORDER BY last_seen DESC, user_id) - 1 AS seat
                        FROM web_blackjack_table_presence
                        WHERE table_id=1
                    )
                    UPDATE web_blackjack_table_presence p
                    SET seat_index=ranked.seat
                    FROM ranked
                    WHERE p.table_id=1 AND p.user_id=ranked.user_id
                """)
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
                        SET username=%s, last_seen=NOW()
                        WHERE table_id=1 AND user_id=%s
                    """, (username, uid))
                cursor.execute("CREATE UNIQUE INDEX web_blackjack_presence_seat_uq ON web_blackjack_table_presence(table_id,seat_index) WHERE seat_index IS NOT NULL")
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
    if not session.get("csrf_token") or request.headers.get("X-CSRF-Token")!=session.get("csrf_token"):
        return jsonify({"ok":False,"error":"csrf_failed"}),403
    data=request.get_json(silent=True) or {}
    try: table_id=int(data.get("table_id",0))
    except (TypeError,ValueError): table_id=0
    if table_id != 1:return jsonify({"ok":False,"error":"invalid_table"}),400
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("UPDATE web_blackjack_table_presence SET last_seen=NOW() WHERE table_id=%s AND user_id=%s",(table_id,str(user["id"])))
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_table_presence (
                    table_id SMALLINT NOT NULL, user_id TEXT NOT NULL,
                    username TEXT NOT NULL DEFAULT 'Player',
                    seat_index SMALLINT,
                    last_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    PRIMARY KEY(table_id,user_id))""")
                cursor.execute("DELETE FROM web_blackjack_table_presence WHERE last_seen < NOW() - INTERVAL '45 seconds'")
                cursor.execute("ALTER TABLE web_blackjack_table_presence ADD COLUMN IF NOT EXISTS seat_index SMALLINT")
                cursor.execute("""
                    WITH ranked AS (
                        SELECT table_id, user_id,
                               ROW_NUMBER() OVER (PARTITION BY table_id ORDER BY user_id) - 1 AS seat
                        FROM web_blackjack_table_presence WHERE seat_index IS NULL
                    )
                    UPDATE web_blackjack_table_presence p
                    SET seat_index = ranked.seat
                    FROM ranked
                    WHERE p.table_id=ranked.table_id AND p.user_id=ranked.user_id
                """)
                cursor.execute("""SELECT user_id, username, seat_index
                    FROM web_blackjack_table_presence
                    WHERE table_id=%s ORDER BY seat_index""", (table_id,))
                rows = cursor.fetchall()
            connection.commit()
        players = [
            {"user_id": str(row[0]), "username": str(row[1]),
             "seat_index": int(row[2]), "is_me": str(row[0]) == uid}
            for row in rows
        ]
        my_seat = next((p["seat_index"] for p in players if p["is_me"]), None)
        return jsonify({"ok": True, "table_id": table_id, "players": players,
                         "my_seat": my_seat, "count": len(players)})
    except Exception:
        app.logger.exception("Blackjack table state failed")
        return jsonify({"ok": False, "error": "table_state_failed"}), 503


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
            # Discord's verified primary_guild metadata indicates whether a server tag is enabled.
            "server_tag_enabled": bool((user.get("primary_guild") or {}).get("identity_enabled")),
            "server_tag_guild_id": str((user.get("primary_guild") or {}).get("identity_guild_id") or ""),
            "server_tag": str((user.get("primary_guild") or {}).get("tag") or ""),
        }
        return redirect("/")
    except (HTTPError, URLError, KeyError, ValueError, TimeoutError):
        app.logger.exception("Discord OAuth callback failed")
        return "Discord認証に失敗しました。もう一度ログインしてください。", 502


@app.post("/api/presence")
def api_presence():
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    user = session.get("user")
    try:
        ensure_presence_table()
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                            (visitor_id, user_id, username, display_name, avatar, authenticated, last_seen, game_name)
                        VALUES (%s, %s, %s, %s, %s, TRUE, NOW(), %s)
                        ON CONFLICT (visitor_id) DO UPDATE SET
                            user_id = EXCLUDED.user_id, username = EXCLUDED.username,
                            display_name = EXCLUDED.display_name, avatar = EXCLUDED.avatar,
                            authenticated = TRUE, last_seen = NOW(),
                            game_name = EXCLUDED.game_name
                    """, (visitor_id, user["id"], user.get("username"),
                          user.get("display_name") or user.get("username") or "Discord User",
                          user.get("avatar"), str(request.json.get("game") or "ホーム")[:40]))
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT display_name, username, avatar, authenticated, game_name
                    FROM web_presence
                    WHERE authenticated = TRUE
                      AND last_seen >= NOW() - (%s * INTERVAL '1 second')
                    ORDER BY last_seen DESC
                """, (PRESENCE_ACTIVE_SECONDS,))
                rows = cursor.fetchall()
        users = [{"display_name": r[0], "username": r[1], "avatar": r[2], "authenticated": bool(r[3]), "game": r[4] or "ホーム"} for r in rows]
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                    SELECT s.user_id,
                           (SELECT display_name FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           (SELECT username FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           (SELECT avatar FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           COUNT(*), MIN(s.first_seen), MAX(s.last_seen)
                    FROM web_visit_sessions s
                    GROUP BY s.user_id
                    ORDER BY MAX(s.last_seen) DESC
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
    try:
        user_id = str(user["id"])
        balance = int(read_owo_score(user_id))
        with db_connection(DATABASE_URL, connect_timeout=8, read_only=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT bet, streak, status
                    FROM web_coinflip_active_rounds
                    WHERE user_id=%s
                """, (user_id,))
                row = cursor.fetchone()
        active = {"bet": int(row[0]), "streak": int(row[1])} if row and row[2] == "active" else None
        return jsonify({"ok": True, "currency": "OWO", "balance": balance,
                        "active_round": active, "max_bet": 1000000})
    except Exception:
        app.logger.exception("Coinflip state failed")
        return jsonify({"ok": False, "error": "balance_read_failed",
                        "message": "OWO残高を取得できませんでした。再読み込みしてください。"}), 503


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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                record_web_game_activity(cursor, user, 'COIN FLIP', currency, bet, payout, payout-bet)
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
            # Discord's verified primary_guild metadata indicates whether a server tag is enabled.
            "server_tag_enabled": bool((user.get("primary_guild") or {}).get("identity_enabled")),
            "server_tag_guild_id": str((user.get("primary_guild") or {}).get("identity_guild_id") or ""),
            "server_tag": str((user.get("primary_guild") or {}).get("tag") or ""),
        }
        return redirect("/")
    except (HTTPError, URLError, KeyError, ValueError, TimeoutError):
        app.logger.exception("Discord OAuth callback failed")
        return "Discord認証に失敗しました。もう一度ログインしてください。", 502


@app.get("/api/wallet/wagering")
def api_wallet_wagering():
    user = session.get("user")
    if not user:
        return jsonify({"error": "authentication_required"}), 401
    user_id = str(user.get("id") or "")
    required = 15000000
    try:
        with connect() as connection:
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
                    SELECT amount, granted_at
                    FROM web_welcome_bonus WHERE user_id=%s
                """, (user_id,))
                bonus = cursor.fetchone()
                if not bonus:
                    return jsonify({"ok": True, "bonus_granted": False})
                cursor.execute("""
                    SELECT COALESCE(SUM(bet), 0)
                    FROM web_game_activity
                    WHERE user_id=%s AND currency='OWO'
                """, (user_id,))
                row = cursor.fetchone()
                total_bet = int(row[0] or 0) if row else 0
        remaining = max(0, required - total_bet)
        return jsonify({
            "ok": True, "currency": "OWO",
            "required_bet": required, "total_bet": total_bet,
            "remaining_bet": remaining, "eligible": remaining == 0,
            "welcome_bonus": int(bonus[0]), "bonus_granted": True,
        })
    except Exception:
        app.logger.exception("Could not load wallet wagering progress")
        return jsonify({"error": "wagering_progress_unavailable"}), 503


@app.get("/api/me/stats")
def api_me_stats():
    user = session.get("user")
    if not user:
        return jsonify({"error": "authentication_required"}), 401
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                    SELECT COUNT(*), COALESCE(SUM(bet), 0),
                           COALESCE(SUM(win_amount), 0),
                           COALESCE(SUM(net_result), 0),
                           COALESCE(MAX(bet), 0),
                           COALESCE(MAX(win_amount), 0)
                    FROM web_game_activity
                    WHERE user_id = %s AND currency = 'OWO'
                """, (str(user.get("id") or ""),))
                totals = cursor.fetchone()
                cursor.execute("""
                    SELECT game_name, COUNT(*), COALESCE(SUM(bet), 0),
                           COALESCE(SUM(win_amount), 0),
                           COALESCE(SUM(net_result), 0)
                    FROM web_game_activity
                    WHERE user_id = %s AND currency = 'OWO'
                    GROUP BY game_name
                    ORDER BY SUM(bet) DESC, game_name ASC
                """, (str(user.get("id") or ""),))
                games = cursor.fetchall()
        return jsonify({
            "ok": True,
            "currency": "OWO",
            "totals": {
                "plays": int(totals[0] or 0),
                "total_bet": int(totals[1] or 0),
                "total_won": int(totals[2] or 0),
                "net": int(totals[3] or 0),
                "max_bet": int(totals[4] or 0),
                "max_win": int(totals[5] or 0),
            },
            "games": [{
                "game": row[0],
                "plays": int(row[1] or 0),
                "total_bet": int(row[2] or 0),
                "total_won": int(row[3] or 0),
                "net": int(row[4] or 0),
            } for row in games],
        })
    except Exception:
        app.logger.exception("Could not load game statistics")
        return jsonify({"error": "statistics_unavailable"}), 503


@app.get("/api/me")
def api_me():
    total_started = time.perf_counter()
    request_id = getattr(g, "request_id", secrets.token_hex(5))

    auth_started = time.perf_counter()
    user = session.get("user")
    auth_ms = (time.perf_counter() - auth_started) * 1000

    if not user:
        app.logger.warning(
            "BALANCE_API request_id=%s path=/api/me cache=not_applicable connection_ms=0 query_ms=0 remote_sync_ms=0 sync_ran=false stale=false auth_ms=%.2f total_ms=%.2f status=200 authenticated=false",
            request_id, auth_ms, (time.perf_counter() - total_started) * 1000,
        )
        return jsonify({"authenticated": False}), 200

    owner = is_owner()
    if not DATABASE_URL:
        return jsonify({
            "authenticated": True, "user": user,
            "is_owner": owner,
            "error": "database_unavailable",
        }), 503

    try:
        prep_started = time.perf_counter()
        csrf_token = session.setdefault("csrf_token", secrets.token_urlsafe(32))
        # Issue a user-bound signed token specifically for DICE.
        dice_csrf_token = DICE_CSRF_SERIALIZER.dumps({
            "id": str(user.get("id") or ""),
            "username": str(user.get("username") or ""),
        })
        prep_ms = (time.perf_counter() - prep_started) * 1000

        score_started = time.perf_counter()
        score, db_metrics = read_owo_score(user["id"], request_id=request_id, return_meta=True)
        score_ms = (time.perf_counter() - score_started) * 1000

        total_ms = (time.perf_counter() - total_started) * 1000
        app.logger.warning(
            "BALANCE_REQUEST request_id=%s path=/api/me cache=%s "
            "connection_ms=%.2f query_ms=%.2f remote_sync_ms=%.2f sync_ran=%s stale=%s "
            "auth_ms=%.2f prep_ms=%.2f score_ms=%.2f total_ms=%.2f status=200",
            request_id, db_metrics["cache"], db_metrics["connection_ms"],
            db_metrics["query_ms"], db_metrics["remote_sync_ms"],
            db_metrics["sync_ran"], db_metrics["stale"], auth_ms, prep_ms, score_ms, total_ms,
        )
        return jsonify({
            "authenticated": True,
            "user": user,
            "balance": score,
            "owo_balance": score,
            "score": score,
            "is_owner": owner,
            "csrf_token": csrf_token,
            "dice_csrf_token": dice_csrf_token,
            "stale": db_metrics["stale"],
        })
    except Exception:
        app.logger.exception(
            "BALANCE_API id=%s path=/api/me failed total_ms=%.2f",
            request_id, (time.perf_counter() - total_started) * 1000,
        )
        return jsonify({
            "authenticated": True, "user": user,
            "is_owner": owner,
            "error": "score_unavailable",
        }), 503

@app.post("/api/presence")
def api_presence():
    if not DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    user = session.get("user")
    try:
        ensure_presence_table()
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                            (visitor_id, user_id, username, display_name, avatar, authenticated, last_seen, game_name)
                        VALUES (%s, %s, %s, %s, %s, TRUE, NOW(), %s)
                        ON CONFLICT (visitor_id) DO UPDATE SET
                            user_id = EXCLUDED.user_id, username = EXCLUDED.username,
                            display_name = EXCLUDED.display_name, avatar = EXCLUDED.avatar,
                            authenticated = TRUE, last_seen = NOW(),
                            game_name = EXCLUDED.game_name
                    """, (visitor_id, user["id"], user.get("username"),
                          user.get("display_name") or user.get("username") or "Discord User",
                          user.get("avatar"), str(request.json.get("game") or "ホーム")[:40]))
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT display_name, username, avatar, authenticated, game_name
                    FROM web_presence
                    WHERE authenticated = TRUE
                      AND last_seen >= NOW() - (%s * INTERVAL '1 second')
                    ORDER BY last_seen DESC
                """, (PRESENCE_ACTIVE_SECONDS,))
                rows = cursor.fetchall()
        users = [{"display_name": r[0], "username": r[1], "avatar": r[2], "authenticated": bool(r[3]), "game": r[4] or "ホーム"} for r in rows]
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                    SELECT s.user_id,
                           (SELECT display_name FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           (SELECT username FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           (SELECT avatar FROM web_visit_sessions v WHERE v.user_id=s.user_id ORDER BY v.last_seen DESC LIMIT 1),
                           COUNT(*), MIN(s.first_seen), MAX(s.last_seen)
                    FROM web_visit_sessions s
                    GROUP BY s.user_id
                    ORDER BY MAX(s.last_seen) DESC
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
    try:
        user_id = str(user["id"])
        balance = int(read_owo_score(user_id))
        with db_connection(DATABASE_URL, connect_timeout=8, read_only=True) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    SELECT bet, streak, status
                    FROM web_coinflip_active_rounds
                    WHERE user_id=%s
                """, (user_id,))
                row = cursor.fetchone()
        active = {"bet": int(row[0]), "streak": int(row[1])} if row and row[2] == "active" else None
        return jsonify({"ok": True, "currency": "OWO", "balance": balance,
                        "active_round": active, "max_bet": 1000000})
    except Exception:
        app.logger.exception("Coinflip state failed")
        return jsonify({"ok": False, "error": "balance_read_failed",
                        "message": "OWO残高を取得できませんでした。再読み込みしてください。"}), 503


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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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
                record_web_game_activity(cursor, user, 'COIN FLIP', currency, bet, payout, payout-bet)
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

# ==================================================
# CHICKEN CLASSIC ROAD — OWO score ledger
# ==================================================
CHICKEN_CLASSIC_DIFFICULTIES = {
    "easy": {"fail": 0.08, "multipliers": [1.03,1.07,1.12,1.17,1.23,1.29,1.36,1.44,1.53,1.63,1.75,1.88,2.04,2.22,2.45,2.72,3.06,3.50,4.08,4.90]},
    "medium": {"fail": 0.16, "multipliers": [1.12,1.28,1.47,1.70,1.98,2.33,2.76,3.31,4.03,4.98,6.26,8.05,10.60,14.40,20.30,30.10,47.50,81.00,152.00,320.00]},
    "hard": {"fail": 0.25, "multipliers": [1.25,1.62,2.12,2.82,3.80,5.20,7.25,10.30,14.90,22.10,33.80,53.50,88.00,152.00,278.00,540.00,1140.00,2650.00]},
    "hardcore": {"fail": 0.40, "multipliers": [1.60,2.65,4.50,7.80,13.80,25.00,46.50,89.00,176.00,360.00,765.00,1700.00,4000.00,10000.00]}
}

_CHICKEN_SCHEMA_READY = False
_CHICKEN_SCHEMA_LOCK = threading.Lock()

def chicken_ensure_tables(cursor):
    global _CHICKEN_SCHEMA_READY
    if _CHICKEN_SCHEMA_READY:
        return
    with _CHICKEN_SCHEMA_LOCK:
        if _CHICKEN_SCHEMA_READY:
            return
        cursor.execute("""CREATE TABLE IF NOT EXISTS web_chicken_rounds (
            round_id BIGSERIAL PRIMARY KEY,user_id TEXT NOT NULL,currency TEXT NOT NULL DEFAULT 'OWO',
            bet BIGINT NOT NULL,steps INTEGER NOT NULL DEFAULT 0,
            state JSONB NOT NULL DEFAULT '{}'::jsonb,finished BOOLEAN NOT NULL DEFAULT FALSE,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        )""")
        cursor.execute("ALTER TABLE web_chicken_rounds ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'OWO'")
        cursor.execute("ALTER TABLE web_chicken_rounds ADD COLUMN IF NOT EXISTS difficulty TEXT NOT NULL DEFAULT 'easy'")
        cursor.execute("CREATE INDEX IF NOT EXISTS web_chicken_active_idx ON web_chicken_rounds(user_id) WHERE finished=FALSE")
        _CHICKEN_SCHEMA_READY = True

def chicken_currency(data_or_args):
    currency = data_or_args.get("currency", "OWO")
    return "OWO" if currency == "OWO" else None

def chicken_multiplier(difficulty, steps):
    config = CHICKEN_CLASSIC_DIFFICULTIES.get(difficulty, CHICKEN_CLASSIC_DIFFICULTIES["easy"])
    if steps <= 0:
        return 1.0
    return config["multipliers"][min(int(steps), len(config["multipliers"])) - 1]

@app.get("/chicken")
@app.get("/chicken.html")
@app.get("/chicken-road")
@app.get("/chicken-road/")
@app.get("/chicken-classic-road")
@app.get("/chicken-classic-road/")
def chicken_road_page():
    # All Chicken Road entry points use the requested new-chicken Canvas implementation.
    # Keep the server-authoritative OWO endpoints unchanged.
    response = send_from_directory(os.path.join(BASE_DIR, "new-chicken"), "index.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.get("/api/chicken/state")
def api_chicken_state():
    user_id=th_require_user()
    if not user_id: return jsonify({"error":"login_required"}),401
    currency=chicken_currency(request.args)
    if not currency: return jsonify({"error":"invalid_currency"}),400
    try:
        with db_connection(DATABASE_URL,connect_timeout=8,read_only=_CHICKEN_SCHEMA_READY) as connection:
            with connection.cursor() as cursor:
                chicken_ensure_tables(cursor)
                balance=excavation_read_balance(cursor,str(user_id),currency)
                cursor.execute("""SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds
                    WHERE user_id=%s AND finished=FALSE ORDER BY round_id DESC LIMIT 1""",(str(user_id),))
                row=cursor.fetchone()
                active=None
                if row:
                    rid,bet,steps,round_currency,difficulty=row
                    active={"round_id":int(rid),"bet":int(bet),"steps":int(steps),
                            "currency":round_currency,"difficulty":difficulty,
                            "multiplier":chicken_multiplier(difficulty,steps)}
        return jsonify({"balance":balance,"currency":currency,"active":active})
    except Exception:
        app.logger.exception("Chicken state failed"); return jsonify({"error":"state_unavailable"}),503

@app.post("/api/chicken/start")
def api_chicken_start():
    user_id=th_require_user()
    if not user_id: return jsonify({"error":"login_required"}),401
    data=request.get_json(silent=True) or {}
    currency=chicken_currency(data)
    if not currency: return jsonify({"error":"invalid_currency"}),400
    difficulty=data.get("difficulty","easy")
    if difficulty not in CHICKEN_CLASSIC_DIFFICULTIES:
        return jsonify({"error":"invalid_difficulty","message":"難易度を選び直してね。"}),400
    try: bet=int(data.get("bet"))
    except (TypeError,ValueError): return jsonify({"error":"invalid_bet","message":"BETを確認してね。"}),400
    if bet<1 or bet>1000000: return jsonify({"error":"invalid_bet","message":"BETは1〜1,000,000で指定してね。"}),400
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                chicken_ensure_tables(cursor)
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))",(str(user_id),))
                cursor.execute("SELECT round_id FROM web_chicken_rounds WHERE user_id=%s AND finished=FALSE LIMIT 1 FOR UPDATE",(str(user_id),))
                if cursor.fetchone(): connection.rollback(); return jsonify({"error":"active_round","message":"進行中のゲームを先に終了してね。"}),409
                balance=excavation_read_balance(cursor,str(user_id),currency,lock=True)
                if balance<bet: connection.rollback(); return jsonify({"error":"insufficient_balance","message":"残高が足りないよ。"}),400
                new_balance=balance-bet
                excavation_write_balance(cursor,str(user_id),currency,new_balance)
                verified_balance=excavation_read_balance(cursor,str(user_id),currency,lock=True)
                if verified_balance != new_balance:
                    connection.rollback()
                    app.logger.error("Chicken bet debit mismatch user=%s currency=%s expected=%s actual=%s",user_id,currency,new_balance,verified_balance)
                    return jsonify({"error":"bet_debit_failed","message":"BETの引き落としを確認できなかったよ。残高は変更していないよ。"}),503
                cursor.execute("""INSERT INTO web_chicken_rounds(user_id,currency,bet,difficulty)
                    VALUES(%s,%s,%s,%s) RETURNING round_id""",(str(user_id),currency,bet,difficulty))
                rid=int(cursor.fetchone()[0])
            connection.commit()
        return jsonify({"ok":True,"round_id":rid,"balance":verified_balance,"currency":currency,"bet":bet,"difficulty":difficulty})
    except Exception:
        app.logger.exception("Chicken start failed"); return jsonify({"error":"start_failed"}),503

@app.post("/api/chicken/step")
def api_chicken_step():
    import random
    user_id=th_require_user()
    if not user_id: return jsonify({"error":"login_required"}),401
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                chicken_ensure_tables(cursor)
                cursor.execute("""SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds
                    WHERE user_id=%s AND finished=FALSE ORDER BY round_id DESC LIMIT 1 FOR UPDATE""",(str(user_id),))
                row=cursor.fetchone()
                if not row: connection.rollback(); return jsonify({"error":"no_round","message":"先にBETしてスタートしてね。"}),409
                rid,bet,steps,currency,difficulty=int(row[0]),int(row[1]),int(row[2]),row[3],row[4]
                config=CHICKEN_CLASSIC_DIFFICULTIES.get(difficulty,CHICKEN_CLASSIC_DIFFICULTIES["easy"])
                if steps >= len(config["multipliers"]):
                    connection.rollback()
                    return jsonify({"error":"round_complete","message":"このコースはゴール済みだよ。"}),409
                balance=excavation_read_balance(cursor,str(user_id),currency,lock=True)
                steps+=1
                crashed=random.random() < config["fail"]
                multiplier=chicken_multiplier(difficulty,steps)
                if crashed:
                    cursor.execute("UPDATE web_chicken_rounds SET steps=%s,finished=TRUE WHERE round_id=%s",(steps,rid))
                    record_web_game_activity(cursor,session.get("user") or {},"CHICKEN CLASSIC ROAD",currency,bet,0,-bet)
                else:
                    cursor.execute("UPDATE web_chicken_rounds SET steps=%s WHERE round_id=%s",(steps,rid))
            connection.commit()
        return jsonify({"ok":True,"balance":balance,"steps":steps,"multiplier":multiplier,"crashed":crashed,"currency":currency,"difficulty":difficulty})
    except Exception:
        app.logger.exception("Chicken step failed"); return jsonify({"error":"step_failed"}),503

@app.post("/api/chicken/cashout")
def api_chicken_cashout():
    user_id=th_require_user()
    if not user_id: return jsonify({"error":"login_required"}),401
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                chicken_ensure_tables(cursor)
                cursor.execute("""SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds
                    WHERE user_id=%s AND finished=FALSE ORDER BY round_id DESC LIMIT 1 FOR UPDATE""",(str(user_id),))
                row=cursor.fetchone()
                if not row: connection.rollback(); return jsonify({"error":"no_round","message":"キャッシュアウトできるゲームがないよ。"}),409
                rid,bet,steps,currency,difficulty=int(row[0]),int(row[1]),int(row[2]),row[3],row[4]
                if steps <= 0:
                    connection.rollback()
                    return jsonify({"error":"cashout_too_early","message":"1歩進んでからFINISH RUNできるよ。"}),409
                balance=excavation_read_balance(cursor,str(user_id),currency,lock=True)
                multiplier=chicken_multiplier(difficulty,steps)
                payout=int(bet*multiplier)
                excavation_write_balance(cursor,str(user_id),currency,balance+payout)
                cursor.execute("UPDATE web_chicken_rounds SET finished=TRUE WHERE round_id=%s",(rid,))
                record_web_game_activity(cursor,session.get("user") or {},"CHICKEN CLASSIC ROAD",currency,bet,payout,payout-bet)
            connection.commit()
        return jsonify({"ok":True,"balance":balance+payout,"payout":payout,"multiplier":multiplier,"currency":currency})
    except Exception:
        app.logger.exception("Chicken cashout failed"); return jsonify({"error":"cashout_failed"}),503


# ==================================================
# CRASH — server-authoritative virtual-score game
# ==================================================
def excavation_read_balance(cursor, user_id, currency="OWO", lock=False):
    # CRASH uses the shared OWO virtual-score ledger.
    if str(currency).upper() != "OWO":
        raise ValueError("unsupported_currency")
    if lock:
        cursor.execute(
            "INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,0) "
            "ON CONFLICT (user_id) DO NOTHING",
            (str(user_id),),
        )
    query = "SELECT balance FROM web_owo_balances WHERE user_id=%s"
    if lock:
        query += " FOR UPDATE"
    cursor.execute(query, (str(user_id),))
    row = cursor.fetchone()
    return int(row[0] or 0) if row else 0


def excavation_write_balance(cursor, user_id, currency, balance):
    if str(currency).upper() != "OWO":
        raise ValueError("unsupported_currency")
    cursor.execute(
        "INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,%s) "
        "ON CONFLICT (user_id) DO UPDATE SET balance=EXCLUDED.balance",
        (str(user_id), int(balance)),
    )


def crash_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_crash_rounds (
            round_id BIGSERIAL PRIMARY KEY,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            bet BIGINT NOT NULL,
            crash_multiplier NUMERIC(10,2) NOT NULL,
            crash_after_seconds NUMERIC(12,5) NOT NULL,
            started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            finished BOOLEAN NOT NULL DEFAULT FALSE,
            cashed_out BOOLEAN NOT NULL DEFAULT FALSE,
            payout BIGINT NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS web_crash_active_idx ON web_crash_rounds(user_id) WHERE finished=FALSE")

def crash_currency(data):
    return "OWO"

def crash_multiplier_at(elapsed):
    elapsed = max(0.0, float(elapsed))
    return math.exp(min(12.0, .085 * elapsed + .0042 * (elapsed ** 1.65)))

def crash_seconds_for_multiplier(multiplier):
    lo, hi = 0.0, 180.0
    for _ in range(48):
        mid = (lo + hi) / 2
        if crash_multiplier_at(mid) < multiplier:
            lo = mid
        else:
            hi = mid
    return hi

@app.get("/api/crash/state")
def api_crash_state():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    currency = crash_currency(request.args)
    if not currency:
        return jsonify({"error": "invalid_currency"}), 400
    try:
        # Balance comes from the shared short-lived OWO cache; do not add a
        # second wallet query to every Crash state poll.
        balance = read_owo_score(user["id"])
        # The table is initialized by /api/crash/start. Avoid DDL and use a
        # shorter connection timeout on this frequently-polled endpoint.
        with db_connection(DATABASE_URL, connect_timeout=2) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(user["id"]),))
                cursor.execute("""
                    SELECT round_id, bet, currency, crash_multiplier, crash_after_seconds,
                           EXTRACT(EPOCH FROM (NOW()-started_at)), cashed_out, payout
                    FROM web_crash_rounds
                    WHERE user_id=%s AND finished=FALSE
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (str(user["id"]),))
                row = cursor.fetchone()
                active = None
                if row:
                    rid, bet, round_currency, crash_mult, crash_after, elapsed, cashed, payout = row
                    elapsed = float(elapsed or 0)
                    crash_after = float(crash_after)
                    if elapsed >= crash_after:
                        cursor.execute("UPDATE web_crash_rounds SET finished=TRUE WHERE round_id=%s", (rid,))
                        if not cashed:
                            record_web_game_activity(cursor, user, "CRASH", round_currency, bet, 0, -bet)
                    else:
                        active = {
                            "round_id": int(rid), "bet": int(bet), "currency": round_currency,
                            "elapsed": elapsed, "multiplier": round(float(crash_multiplier_at(elapsed)), 2),
                            "cashed_out": bool(cashed), "payout": int(payout or 0)
                        }
            connection.commit()
        return jsonify({"ok": True, "balance": balance, "currency": currency, "active": active})
    except Exception:
        app.logger.exception("Crash state failed")
        return jsonify({"error": "state_unavailable"}), 503

@app.post("/api/crash/start")
def api_crash_start():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    data = request.get_json(silent=True) or {}
    currency = crash_currency(data)
    if not currency:
        return jsonify({"error": "invalid_currency"}), 400
    try:
        bet = int(data.get("bet"))
    except (TypeError, ValueError):
        return jsonify({"error": "invalid_bet"}), 400
    if bet < 10 or bet > 1000000:
        return jsonify({"error": "invalid_bet", "message": "BETは10〜1,000,000で指定してね。"}), 400
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(user["id"]),))
                cursor.execute("SELECT round_id FROM web_crash_rounds WHERE user_id=%s AND finished=FALSE LIMIT 1 FOR UPDATE", (str(user["id"]),))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のラウンドがあるよ。"}), 409
                balance = excavation_read_balance(cursor, str(user["id"]), currency, lock=True)
                if balance < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "選択中のスコア残高が足りないよ。"}), 400
                excavation_write_balance(cursor, str(user["id"]), currency, balance - bet)
                # Server chooses the crash point; the browser never receives it.
                crash_mult = 1.00 if secrets.randbelow(1000) < 30 else min(120.0, max(1.01, .97 / max(.0001, 1 - secrets.randbelow(999900) / 1000000)))
                crash_mult = math.floor(crash_mult * 100) / 100
                crash_after = crash_seconds_for_multiplier(crash_mult)
                cursor.execute("""
                    INSERT INTO web_crash_rounds
                    (user_id,currency,bet,crash_multiplier,crash_after_seconds)
                    VALUES(%s,%s,%s,%s,%s) RETURNING round_id
                """, (str(user["id"]), currency, bet, crash_mult, crash_after))
                round_id = int(cursor.fetchone()[0])
            connection.commit()
        invalidate_owo_balance_cache()
        return jsonify({"ok": True, "round_id": round_id, "balance": balance - bet,
                        "bet": bet, "currency": currency})
    except Exception:
        app.logger.exception("Crash start failed")
        return jsonify({"error": "start_failed"}), 503

@app.post("/api/crash/cashout")
def api_crash_cashout():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    data = request.get_json(silent=True) or {}
    try:
        client_elapsed = float(data.get("client_elapsed"))
        if not math.isfinite(client_elapsed) or client_elapsed < 0:
            client_elapsed = None
    except (TypeError, ValueError):
        client_elapsed = None
    try:
        # The table is created when a round starts. Do not run DDL on this
        # latency-sensitive path: CREATE TABLE/INDEX checks can add avoidable
        # catalog-lock and round-trip overhead to every cashout.
        with db_connection(DATABASE_URL, connect_timeout=2) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (str(user["id"]),))
                cursor.execute("""
                    SELECT round_id, bet, currency, crash_after_seconds,
                           EXTRACT(EPOCH FROM (NOW()-started_at))
                    FROM web_crash_rounds
                    WHERE user_id=%s AND finished=FALSE
                    ORDER BY round_id DESC LIMIT 1 FOR UPDATE
                """, (str(user["id"]),))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error": "no_round", "message": "利確できるラウンドがないよ。"}), 409
                rid, bet, currency, crash_after, elapsed = row
                server_elapsed = max(0.0, float(elapsed or 0))
                # Honor the user's click-time multiplier when the request was delayed
                # in transit, but reject stale/future client clocks outside a narrow window.
                click_is_recent = (
                    client_elapsed is not None
                    and client_elapsed <= server_elapsed + 0.5
                    and client_elapsed < float(crash_after)
                )
                settle_elapsed = client_elapsed if click_is_recent else server_elapsed
                if settle_elapsed >= float(crash_after):
                    cursor.execute("UPDATE web_crash_rounds SET finished=TRUE WHERE round_id=%s", (rid,))
                    record_web_game_activity(cursor, user, "CRASH", currency, bet, 0, -bet)
                    connection.commit()
                    balance = excavation_read_balance(cursor, str(user["id"]), currency)
                    return jsonify({"error": "crashed", "balance": balance}), 409
                multiplier = round(crash_multiplier_at(settle_elapsed), 2)
                payout = int(int(bet) * multiplier)
                balance = excavation_read_balance(cursor, str(user["id"]), currency, lock=True)
                excavation_write_balance(cursor, str(user["id"]), currency, balance + payout)
                cursor.execute("""
                    UPDATE web_crash_rounds SET finished=TRUE, cashed_out=TRUE, payout=%s
                    WHERE round_id=%s
                """, (payout, rid))
                record_web_game_activity(cursor, user, "CRASH", currency, bet, payout, payout - int(bet))
            connection.commit()
        invalidate_owo_balance_cache()
        return jsonify({"ok": True, "balance": balance + payout, "payout": payout,
                        "multiplier": multiplier, "currency": currency})
    except Exception:
        app.logger.exception("Crash cashout failed")
        return jsonify({"error": "cashout_failed"}), 503



# ==================================================
# BLACKJACK — shared table state (server-authoritative)
# ==================================================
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
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""CREATE TABLE IF NOT EXISTS web_blackjack_shared_tables (
                    table_id SMALLINT PRIMARY KEY,
                    state JSONB NOT NULL DEFAULT '{}'::jsonb,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )""")
                cursor.execute("SELECT state FROM web_blackjack_shared_tables WHERE table_id=%s", (table_id,))
                row = cursor.fetchone()
                state = row[0] if row else {}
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
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    action = str(data.get("action") or "")
    try:
        table_id = int(data.get("table_id", 0))
        bet = int(data.get("bet", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    if table_id != 1 or action not in ("start", "deal", "hit", "stand", "double"):
        return jsonify({"ok": False, "error": "invalid_request"}), 400

    uid = str(user["id"])
    display = str(user.get("display_name") or user.get("username") or "Player")[:32]
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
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

                if action == "start":
                    if bet < 1 or bet > 100000000:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "invalid_bet"}), 400
                    if player or queued:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "already_joined"}), 409
                    if phase in ("playing", "dealer"):
                        if len(waiting) + len(players) >= 7:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "table_full"}), 409
                    elif phase == "betting":
                        if len(players) >= 7:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "table_full"}), 409
                    elif len(waiting) >= 7:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "table_full"}), 409

                    cursor.execute("INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING", (uid,))
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (uid,))
                    balance = int(cursor.fetchone()[0] or 0)
                    if balance < bet:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "insufficient_balance", "balance": balance}), 400
                    cursor.execute("UPDATE web_owo_balances SET balance=balance-%s,updated_at=NOW() WHERE user_id=%s", (bet, uid))
                    new_player = {"user_id": uid, "username": display, "bet": bet,
                                  "cards": [], "status": "waiting", "payout": 0}
                    if phase in ("playing", "dealer"):
                        waiting.append(new_player)
                    elif phase == "betting":
                        players.append(new_player)
                    else:
                        # Start a fresh round. Carry forward players who joined during the previous round.
                        players = waiting + [new_player]
                        state = {"phase": "betting", "players": players, "waiting_players": [],
                                 "dealer_cards": [], "shoe": _bj_new_shoe(), "current_index": 0,
                                 "round_id": secrets.token_urlsafe(12)}
                        secrets.SystemRandom().shuffle(state["shoe"])
                    state["players"] = players
                    state["waiting_players"] = waiting if phase != "waiting" and phase != "finished" else state.get("waiting_players", [])
                    cursor.execute("UPDATE web_blackjack_shared_tables SET state=%s::jsonb,updated_at=NOW() WHERE table_id=%s",
                                   (json.dumps(state), table_id))
                    connection.commit()
                    public_state = dict(state)
                    public_state.pop("shoe", None)
                    return jsonify({"ok": True, "state": public_state, "balance": balance-bet,
                                    "queued": phase in ("playing", "dealer")})

                if action == "deal":
                    if phase != "betting" or not player:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "cannot_deal"}), 409
                    for p in players:
                        if p.get("status") == "waiting":
                            p["cards"] = [_bj_draw(state), _bj_draw(state)]
                            p["status"] = "playing"
                    state["dealer_cards"] = [_bj_draw(state), _bj_draw(state)]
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
                        balance_row = cursor.fetchone()
                        balance = int(balance_row[0] or 0) if balance_row else 0
                        if balance < extra:
                            connection.rollback()
                            return jsonify({"ok": False, "error": "insufficient_balance", "balance": balance}), 400
                        cursor.execute("UPDATE web_owo_balances SET balance=balance-%s,updated_at=NOW() WHERE user_id=%s", (extra, uid))
                        player["bet"] += extra
                        player["cards"].append(_bj_draw(state))
                        player["status"] = "bust" if _bj_card_value(player["cards"]) > 21 else "stood"
                    else:
                        player["status"] = "stood"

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
# BLACKJACK — OWO score settlement
# ==================================================
@app.post("/api/blackjack/start")
def api_blackjack_start():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    try:
        bet = int(data.get("bet", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_bet"}), 400
    if bet < 1 or bet > 100000000:
        return jsonify({"ok": False, "error": "invalid_bet", "message": "BETは1〜100,000,000で指定してください。"}), 400
    # The 3D online Blackjack has exactly one table. Older clients may still
    # submit a stale table number, so normalize it to table 1 instead of rejecting
    # a player who is already standing at the only table.
    table_id = 1
    user_id = str(user["id"])
    round_id = secrets.token_urlsafe(24)
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_blackjack_rounds (
                        round_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        table_id SMALLINT NOT NULL DEFAULT 1,
                        bet BIGINT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'active',
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        settled_at TIMESTAMPTZ
                    )
                """)
                cursor.execute("ALTER TABLE web_blackjack_rounds ADD COLUMN IF NOT EXISTS table_id SMALLINT NOT NULL DEFAULT 1")
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (user_id,))
                cursor.execute(
                    "INSERT INTO web_owo_balances(user_id,balance) VALUES(%s,0) ON CONFLICT(user_id) DO NOTHING",
                    (user_id,))
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                balance = int(cursor.fetchone()[0] or 0)
                if balance < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance", "balance": balance}), 400
                cursor.execute(
                    "UPDATE web_owo_balances SET balance=balance-%s,updated_at=NOW() WHERE user_id=%s",
                    (bet, user_id))
                cursor.execute(
                    "INSERT INTO web_blackjack_rounds(round_id,user_id,table_id,bet) VALUES(%s,%s,%s,%s)",
                    (round_id, user_id, table_id, bet))
                new_balance = balance - bet
            connection.commit()
        return jsonify({"ok": True, "round_id": round_id, "table_id": table_id, "bet": bet,
                        "balance": new_balance, "currency": "OWO"})
    except Exception:
        app.logger.exception("Blackjack start failed")
        return jsonify({"ok": False, "error": "blackjack_start_failed"}), 503


@app.post("/api/blackjack/double")
def api_blackjack_double():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    try:
        amount = int(data.get("amount", 0))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_amount"}), 400
    if not round_id or amount < 1 or amount > 100000000:
        return jsonify({"ok": False, "error": "invalid_request", "message": "追加BET額が無効です。"}), 400
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (user_id,))
                cursor.execute(
                    "SELECT bet FROM web_blackjack_rounds WHERE round_id=%s AND user_id=%s AND status='active' FOR UPDATE",
                    (round_id, user_id))
                round_row = cursor.fetchone()
                if not round_row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "round_not_active"}), 409
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                balance_row = cursor.fetchone()
                balance = int(balance_row[0] or 0) if balance_row else 0
                if balance < amount:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance", "balance": balance}), 400
                cursor.execute("UPDATE web_owo_balances SET balance=balance-%s,updated_at=NOW() WHERE user_id=%s",
                               (amount, user_id))
                cursor.execute("UPDATE web_blackjack_rounds SET bet=bet+%s WHERE round_id=%s",
                               (amount, round_id))
                new_balance = balance - amount
            connection.commit()
        return jsonify({"ok": True, "balance": new_balance, "added": amount})
    except Exception:
        app.logger.exception("Blackjack double failed")
        return jsonify({"ok": False, "error": "blackjack_double_failed"}), 503


@app.post("/api/blackjack/settle")
def api_blackjack_settle():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token") != token:
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    try:
        player_total = int(data.get("player_total", -1))
        dealer_total = int(data.get("dealer_total", -1))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_totals"}), 400
    if not round_id or not (0 <= player_total <= 31 and 0 <= dealer_total <= 31):
        return jsonify({"ok": False, "error": "invalid_request"}), 400
    user_id = str(user["id"])
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (user_id,))
                cursor.execute(
                    "SELECT bet FROM web_blackjack_rounds WHERE round_id=%s AND user_id=%s AND status='active' FOR UPDATE",
                    (round_id, user_id))
                round_row = cursor.fetchone()
                if not round_row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "round_already_settled"}), 409
                bet = int(round_row[0])
                player_bust = player_total > 21
                dealer_bust = dealer_total > 21
                if player_bust or (not dealer_bust and dealer_total > player_total):
                    outcome, payout = "loss", 0
                elif dealer_bust or player_total > dealer_total:
                    outcome, payout = "win", bet * 2
                else:
                    outcome, payout = "push", bet
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE", (user_id,))
                row = cursor.fetchone()
                balance = int(row[0] or 0) if row else 0
                new_balance = balance + payout
                cursor.execute("UPDATE web_owo_balances SET balance=%s,updated_at=NOW() WHERE user_id=%s",
                               (new_balance, user_id))
                cursor.execute(
                    "UPDATE web_blackjack_rounds SET status=%s,settled_at=NOW() WHERE round_id=%s AND status='active'",
                    (outcome, round_id))
                record_web_game_activity(cursor, user, "BLACKJACK", "OWO", bet, payout, payout - bet)
            connection.commit()
        if payout > bet:
            queue_web_win_log(user, "BLACKJACK", bet, payout, "OWO")
        return jsonify({"ok": True, "outcome": outcome, "bet": bet, "payout": payout,
                        "balance": new_balance, "currency": "OWO"})
    except Exception:
        app.logger.exception("Blackjack settlement failed")
        return jsonify({"ok": False, "error": "blackjack_settle_failed"}), 503



SUPPORT_DISCORD_CHANNEL_ID = os.environ.get("SUPPORT_DISCORD_CHANNEL_ID", "1586416217407627304")
SUPPORT_MAX_MESSAGE_LENGTH = 1500

def support_ensure_tables(cursor):
    cursor.execute("""CREATE TABLE IF NOT EXISTS web_support_tickets (
        ticket_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, display_name TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'open', created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    cursor.execute("""CREATE TABLE IF NOT EXISTS web_support_messages (
        message_id TEXT PRIMARY KEY, ticket_id TEXT NOT NULL, sender TEXT NOT NULL,
        body TEXT NOT NULL, discord_message_id TEXT, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    cursor.execute("ALTER TABLE web_support_messages ADD COLUMN IF NOT EXISTS discord_message_id TEXT")
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_web_support_discord_message_unique ON web_support_messages(discord_message_id) WHERE discord_message_id IS NOT NULL")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_web_support_user_ticket ON web_support_tickets(user_id, updated_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_web_support_messages_ticket ON web_support_messages(ticket_id, created_at)")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_web_support_discord_message ON web_support_messages(discord_message_id)")
    cursor.execute("""CREATE TABLE IF NOT EXISTS web_direct_notifications (
        notification_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, title TEXT NOT NULL,
        body TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_web_direct_notifications_user_created ON web_direct_notifications(user_id, created_at)")

def support_send_discord_message(content):
    if not DISCORD_BOT_TOKEN or not SUPPORT_DISCORD_CHANNEL_ID:
        raise RuntimeError("Support Discord channel or bot token is not configured")
    headers={"Authorization":f"Bot {DISCORD_BOT_TOKEN}","Content-Type":"application/json","User-Agent":"MBOT-Web/1.0"}
    payload=json.dumps({"content":content},ensure_ascii=False).encode("utf-8")
    req=Request(f"https://discord.com/api/v10/channels/{SUPPORT_DISCORD_CHANNEL_ID}/messages",data=payload,headers=headers,method="POST")
    with urlopen(req,timeout=12) as response:
        return json.loads(response.read().decode("utf-8"))

@app.get("/api/support/messages")
def api_support_messages():
    user=session.get("user")
    if not user:return jsonify({"ok":False,"error":"login_required"}),401
    if not DATABASE_URL:return jsonify({"ok":False,"error":"database_unavailable"}),503
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                support_ensure_tables(cursor)
                cursor.execute("SELECT ticket_id FROM web_support_tickets WHERE user_id=%s ORDER BY updated_at DESC LIMIT 1",(str(user["id"]),))
                row=cursor.fetchone()
                if not row:
                    connection.commit()
                    return jsonify({"ok":True,"ticket_id":None,"messages":[]})
                ticket_id=str(row[0])
                cursor.execute("SELECT sender,body,created_at FROM web_support_messages WHERE ticket_id=%s ORDER BY created_at ASC,message_id ASC",(ticket_id,))
                rows=cursor.fetchall()
            connection.commit()
        return jsonify({"ok":True,"ticket_id":ticket_id,"messages":[{"sender":r[0],"body":r[1],"created_at":r[2]} for r in rows]})
    except Exception:
        app.logger.exception("Could not load support conversation")
        return jsonify({"ok":False,"error":"support_unavailable"}),503

@app.get("/api/notifications")
def api_notifications():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503
    user_id = str(user.get("id") or "")
    notifications = []
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                support_ensure_tables(cursor)
                cursor.execute("""
                    SELECT m.message_id, m.body, m.created_at
                    FROM web_support_messages m
                    JOIN web_support_tickets t ON t.ticket_id=m.ticket_id
                    WHERE t.user_id=%s AND m.sender <> 'user'
                    ORDER BY m.created_at DESC LIMIT 20
                """, (user_id,))
                for row in cursor.fetchall():
                    notifications.append({"id":"support:"+str(row[0]),"type":"support","message":str(row[1]),"created_at":row[2].isoformat() if row[2] else None})
                cursor.execute("""
                    SELECT notification_id, title, body, created_at FROM web_direct_notifications
                    WHERE user_id=%s ORDER BY created_at DESC LIMIT 30
                """, (user_id,))
                for row in cursor.fetchall():
                    notifications.append({"id":"direct:"+str(row[0]),"type":"direct","title":str(row[1]),"message":str(row[2]),"created_at":row[3].isoformat() if row[3] else None})
            connection.commit()
        notifications.sort(key=lambda item: item.get("created_at") or "", reverse=True)
        return jsonify({"ok":True,"notifications":notifications[:30]})
    except Exception:
        app.logger.exception("Could not load notifications")
        return jsonify({"ok":False,"error":"notifications_unavailable"}),503


@app.post("/api/admin/notifications")
def api_admin_create_notification():
    auth = request.headers.get("Authorization", "")
    expected = f"Bot {DISCORD_BOT_TOKEN}" if DISCORD_BOT_TOKEN else ""
    if not expected or not secrets.compare_digest(auth, expected):
        return jsonify({"ok":False,"error":"forbidden"}), 403
    if not DATABASE_URL:
        return jsonify({"ok":False,"error":"database_unavailable"}), 503
    data = request.get_json(silent=True) or {}
    user_id = str(data.get("user_id") or "").strip()
    title = str(data.get("title") or "").strip()
    body = str(data.get("body") or "").strip()
    if not user_id.isdigit() or not (17 <= len(user_id) <= 20):
        return jsonify({"ok":False,"error":"invalid_user_id"}), 400
    if not title or len(title) > 100 or not body or len(body) > 1800:
        return jsonify({"ok":False,"error":"invalid_notification"}), 400
    notification_id = secrets.token_urlsafe(18)
    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                support_ensure_tables(cursor)
                cursor.execute("INSERT INTO web_direct_notifications(notification_id,user_id,title,body) VALUES(%s,%s,%s,%s)",(notification_id,user_id,title,body))
            connection.commit()
        return jsonify({"ok":True,"notification_id":notification_id})
    except Exception:
        app.logger.exception("Could not create direct Web notification")
        return jsonify({"ok":False,"error":"notification_create_failed"}), 503


@app.post("/api/support/messages")
def api_support_send_message():
    user=session.get("user")
    if not user:return jsonify({"ok":False,"error":"login_required"}),401
    token=session.get("csrf_token")
    if not token or request.headers.get("X-CSRF-Token")!=token:return jsonify({"ok":False,"error":"csrf_failed"}),403
    if not DATABASE_URL:return jsonify({"ok":False,"error":"database_unavailable"}),503
    data=request.get_json(silent=True) or {}
    body=str(data.get("message") or "").strip()
    if not body or len(body)>SUPPORT_MAX_MESSAGE_LENGTH:
        return jsonify({"ok":False,"error":"invalid_message","message":"メッセージは1〜1500文字で入力してください。"}),400
    user_id=str(user.get("id") or "")
    display_name=str(user.get("display_name") or user.get("username") or "Discord User")[:80]
    ticket_id=secrets.token_urlsafe(12)
    message_id=secrets.token_urlsafe(16)
    try:
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                support_ensure_tables(cursor)
                cursor.execute("SELECT ticket_id FROM web_support_tickets WHERE user_id=%s AND status='open' ORDER BY updated_at DESC LIMIT 1",(user_id,))
                row=cursor.fetchone()
                if row:
                    ticket_id=str(row[0])
                    cursor.execute("UPDATE web_support_tickets SET updated_at=NOW(),display_name=%s WHERE ticket_id=%s AND user_id=%s",(display_name,ticket_id,user_id))
                else:
                    cursor.execute("INSERT INTO web_support_tickets(ticket_id,user_id,display_name) VALUES(%s,%s,%s)",(ticket_id,user_id,display_name))
                cursor.execute("INSERT INTO web_support_messages(message_id,ticket_id,sender,body) VALUES(%s,%s,'user',%s)",(message_id,ticket_id,body))
            connection.commit()
        discord_content=("📩 **MBOT WEB サポート問い合わせ**\n"
            f"Ticket: {ticket_id}\nUser: {display_name} (<@{user_id}>)\nDiscord ID: {user_id}\n\n{body}")
        sent=support_send_discord_message(discord_content)
        discord_id=str(sent.get("id") or "")
        if not discord_id:raise RuntimeError("Discord did not return a message ID")
        with db_connection(DATABASE_URL,connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute("UPDATE web_support_messages SET discord_message_id=%s WHERE message_id=%s",(discord_id,message_id))
                cursor.execute("UPDATE web_support_tickets SET updated_at=NOW() WHERE ticket_id=%s",(ticket_id,))
            connection.commit()
        return jsonify({"ok":True,"ticket_id":ticket_id})
    except Exception:
        app.logger.exception("Could not send support message")
        return jsonify({"ok":False,"error":"support_send_failed","message":"送信できませんでした。時間をおいて再度お試しください。"}),503


# Warm the optimized icon cache during application startup so the first
# visitor does not pay the WebP conversion cost for lobby artwork.
def warm_game_icon_cache():
    registry_path = os.path.join(BASE_DIR, "game_icons.js")
    if not os.path.isfile(registry_path):
        return
    try:
        with open(registry_path, "r", encoding="utf-8") as registry_file:
            registry = registry_file.read()
        icon_paths = sorted({
            ("/game-icon/" + value).split("?", 1)[0]
            for value in re.findall(r'"/game-icon/([^"]+)"', registry)
        })
        if not icon_paths:
            return
        with app.test_client() as client:
            for icon_path in icon_paths:
                try:
                    response = client.get(icon_path)
                    if response.status_code != 200:
                        app.logger.warning("Icon cache warm-up skipped %s (HTTP %s)", icon_path, response.status_code)
                except Exception:
                    app.logger.exception("Icon cache warm-up failed for %s", icon_path)
        app.logger.info("Warmed optimized cache for %s game icons", len(icon_paths))
    except Exception:
        app.logger.exception("Game icon cache warm-up failed")


warm_game_icon_cache()


# COLOR ROULETTE routes are registered with the shared game routing table above.

@app.get("/roulette-colors")
@app.get("/roulette-colors.html")
def roulette_colors_page():
    response = send_from_directory(BASE_DIR, "roulette_colors.html")
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.post("/api/roulette-colors/play")
def api_roulette_colors_play():
    user = session.get("user")
    if not user or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required",
                        "message": "Discord連携が必要です。"}), 401
    token = session.get("csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied or not secrets.compare_digest(token, supplied):
        return jsonify({"ok": False, "error": "csrf_failed",
                        "message": "ページを再読み込みしてください。"}), 403
    if not DATABASE_URL:
        return jsonify({"ok": False, "error": "database_unavailable"}), 503

    data = request.get_json(silent=True) or {}
    raw_bets = data.get("bets")
    allowed = {"red": 2, "green": 14, "dark": 2, "star": 7}
    if not isinstance(raw_bets, dict):
        return jsonify({"ok": False, "error": "invalid_bets"}), 400

    bets = {}
    total_stake = 0
    try:
        for kind in allowed:
            raw_amount = raw_bets.get(kind, 0)
            if isinstance(raw_amount, bool):
                raise ValueError
            amount_float = float(raw_amount)
            if not math.isfinite(amount_float) or not amount_float.is_integer():
                raise ValueError
            amount = int(amount_float)
            if amount < 0 or amount > 1_000_000:
                raise ValueError
            bets[kind] = amount
            total_stake += amount
    except (TypeError, ValueError, OverflowError):
        return jsonify({"ok": False, "error": "invalid_bets",
                        "message": "BET額を確認してください。"}), 400

    if not 1 <= total_stake <= 1_000_000:
        return jsonify({"ok": False, "error": "bet_limit",
                        "message": "合計BETは1〜1,000,000 OWOです。"}), 400

    # The server chooses the outcome; the browser only animates the returned result.
    wheel = (["green"] + ["red"] * 6 + ["dark"] * 7 + ["star"])
    outcome = secrets.choice(wheel)
    payout = bets[outcome] * allowed[outcome]
    user_id = str(user["id"])

    try:
        with db_connection(DATABASE_URL, connect_timeout=8) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO web_owo_balances (user_id,balance) VALUES (%s,0) "
                    "ON CONFLICT (user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id=%s FOR UPDATE",
                    (user_id,),
                )
                row = cursor.fetchone()
                current_balance = int(row[0] or 0) if row else 0
                if current_balance < total_stake:
                    connection.rollback()
                    return jsonify({
                        "ok": False, "error": "insufficient_balance",
                        "balance": current_balance,
                        "message": "OWOスコアが足りません。",
                    }), 400

                new_balance = current_balance - total_stake + payout
                cursor.execute(
                    "UPDATE web_owo_balances SET balance=%s WHERE user_id=%s",
                    (new_balance, user_id),
                )
                record_web_game_activity(
                    cursor, user, "COLOR ROULETTE", "OWO",
                    total_stake, payout, payout - total_stake,
                )
            connection.commit()

        invalidate_owo_balance_cache()
        if payout > total_stake:
            queue_web_win_log(user, "COLOR ROULETTE", total_stake, payout, "OWO")

        return jsonify({
            "ok": True,
            "outcome": outcome,
            "multiplier": allowed[outcome],
            "total_stake": total_stake,
            "payout": payout,
            "net_change": payout - total_stake,
            "balance": new_balance,
            "currency": "OWO",
        })
    except Exception:
        app.logger.exception("Color Roulette play failed")
        return jsonify({"ok": False, "error": "spin_failed",
                        "message": "精算に失敗しました。"}), 503
