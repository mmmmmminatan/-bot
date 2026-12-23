import base64
import asyncio
import json
import math
import os
import random
import re
import traceback
import inspect
import itertools
import sqlite3
import time
from pathlib import Path
from threading import Thread, RLock
from datetime import datetime, timezone, timedelta

import discord
from discord.ext import commands
from discord import app_commands
from flask import Flask, jsonify, redirect, request, session, send_from_directory, send_file, Response
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired
from database import connect, TURSO_DATABASE_URL, TURSO_AUTH_TOKEN, ensure_column, to_isoformat
import secrets
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError


# ==========================================
# 1. ボットの基本設定
# ==========================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(
    command_prefix=["!", "."],
    intents=intents,
    help_command=None,
    case_insensitive=True,
)

# 特定サーバーではゲーム・カジノ系コマンドを無効化
CASINO_DISABLED_GUILD_IDS = {1558869713529086052}
CASINO_DISABLED_COMMANDS = {
    "daily", "jackpot", "color", "dice", "mine", "cash", "balance", "bal",
    "slot", "scratch", "give", "bj", "blackjack", "roulette", "r",
    "th", "treasure_hunt", "hl", "highlow", "guess", "payment",
}

def is_casino_disabled_guild(guild_id):
    return guild_id is not None and int(guild_id) in CASINO_DISABLED_GUILD_IDS

async def casino_guild_prefix_check(ctx):
    if is_casino_disabled_guild(ctx.guild.id if ctx.guild else None):
        command_name = (ctx.command.qualified_name if ctx.command else "").lower()
        if command_name in CASINO_DISABLED_COMMANDS:
            await ctx.reply("このサーバーではゲーム・カジノ機能を利用できません。", mention_author=False)
            return False
    return True

bot.add_check(casino_guild_prefix_check)

async def casino_guild_app_check(interaction):
    if is_casino_disabled_guild(interaction.guild_id):
        command = getattr(interaction, "command", None)
        command_name = (getattr(command, "qualified_name", None) or getattr(command, "name", "")).lower()
        if command_name in CASINO_DISABLED_COMMANDS:
            if interaction.response.is_done():
                await interaction.followup.send("このサーバーではゲーム・カジノ機能を利用できません。", ephemeral=True)
            else:
                await interaction.response.send_message("このサーバーではゲーム・カジノ機能を利用できません。", ephemeral=True)
            return False
    return True

# CommandTreeの全スラッシュコマンドに共通適用
bot.tree.interaction_check = casino_guild_app_check

# Discord Botの実行ループをon_ready内で保持し、Flaskスレッドから安全にログを送る
WEB_BOT_LOOP = None

# ==========================================
# 2. あう検知設定
# ==========================================

# 「あう」を検知（空白や記号を挟んでもOK）
pattern = re.compile(r"あう")

# あう検知メッセージ（黄色：未完了／緑色：完了）
def format_au_charge(amount):
    """万円単位の請求額を、日本語の億・万表記に整える。"""
    amount = int(amount)
    oku, man = divmod(amount, 10000)
    if oku and man:
        return f"{oku:,}億{man:,}万円"
    if oku:
        return f"{oku:,}億円"
    return f"{man:,}万円"


def make_au_message(user, amount, completed=False, charge_stats=None):
    if completed:
        embed = discord.Embed(
            title="✅ お支払い完了",
            description="お支払いが完了いたしました。\n※実際の請求・決済は発生していません。",
            color=discord.Color.green(),
        )
    else:
        description = (
            f"当サーバーの利用規約に違反しているため、{user.mention}に"
            f"**{format_au_charge(amount)}**の請求が届いてます。\n"
            "直ちに下のボタンからお支払いください。"
        )
        if charge_stats:
            description += (
                "\n\n📊 **請求額記録**"
                f"\n最高額：**{format_au_charge(charge_stats['max'])}**"
                f"\n最低額：**{format_au_charge(charge_stats['min'])}**"
            )
        embed = discord.Embed(
            title="⚠️ あうを検知しました ⚠️",
            description=description,
            color=discord.Color.gold(),
        )

    return embed


class AuPaymentView(discord.ui.View):
    def __init__(self, guild_id, target_user_id, amount):
        super().__init__(timeout=300)
        self.guild_id = int(guild_id)
        self.target_user_id = int(target_user_id)
        self.amount = int(amount)
        self.paid = False

    @discord.ui.button(
        label="お支払い",
        style=discord.ButtonStyle.danger,
        emoji="💳",
    )
    async def pay_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button,
    ):
        if interaction.user.id != self.target_user_id:
            await interaction.response.send_message(
                "❌ このボタンは請求対象の本人だけが押せます。",
                ephemeral=True,
            )
            return

        if self.paid:
            await interaction.response.send_message(
                "この請求はすでに支払い済みとして記録されているよ。",
                ephemeral=True,
            )
            return

        # 支払いボタンによる支払い済み記録（Bot内の残高・現金は動かさない）
        record_au_payment(self.guild_id, self.target_user_id, self.amount)
        self.paid = True
        completed_embed = make_au_message(
            interaction.user, self.amount, completed=True
        )
        completed_embed.add_field(
            name="支払い記録",
            value=f"請求額：**{format_au_charge(self.amount)}**\n支払い済みとして記録したよ。",
            inline=False,
        )
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(
            embed=completed_embed,
            view=self,
        )

# ==========================================
# 3. 起動イベント
# ==========================================

@bot.event
async def on_ready():
    if not bot.get_cog("OwoDeposit"):
        try:
            await bot.load_extension("owo_deposit")
            print("OWO score panel extension loaded")
        except Exception:
            print("[OWO EXTENSION LOAD ERROR]")
            traceback.print_exc()
    global WEB_BOT_LOOP
    WEB_BOT_LOOP = asyncio.get_running_loop()
    print(f"[WEB LOG] Discord event loop ready: {WEB_BOT_LOOP.is_running()}")
    print(f"ログイン成功: {bot.user} ({bot.user.id})")
    if not getattr(bot, "_free_score_view_registered", False):
        bot.add_view(FreeScorePanelView())
        bot._free_score_view_registered = True

    try:
        synced = await bot.tree.sync()
        print(f"スラッシュコマンド同期: {len(synced)}個")
        for bj_guild_id in (1573260159403294793, 1573260415474073660):
            try:
                guild_synced = await bot.tree.sync(guild=discord.Object(id=bj_guild_id))
                print(f"[BJ EMOJI] guild {bj_guild_id}: {len(guild_synced)} commands synced")
            except Exception:
                print(f"[BJ EMOJI] guild sync failed: {bj_guild_id}")
                traceback.print_exc()
        await restore_au_timeout_tasks()

    except Exception:
        print("[SLASH SYNC ERROR]")
        traceback.print_exc()

# OwO HighLowの最新カードをチャンネル単位で保持
latest_owo_hl_cards = {}

# ==========================================
# 4. メッセージ検知イベント
# ==========================================

@bot.event
async def on_message(message):

    # 通常のBotは無視するが、OwOのHighLow表示だけは分析用に受信する
    OWOBOT_ID = 408785106942164992
    if message.author.bot and message.author.id != OWOBOT_ID:
        return
    if message.author.id == OWOBOT_ID:
        parts = [message.content or ""]
        for embed in message.embeds:
            parts.extend([embed.title or "", embed.description or ""])
            parts.extend(f"{field.name} {field.value}" for field in embed.fields)
        source_text = "\n".join(parts)
        match = re.search(r"Current\s*Card\s*:\s*(10|[2-9]|11|12|13|14|[JQKA])", source_text, re.IGNORECASE)
        if match:
            raw = match.group(1).upper()
            rank = {"J": 11, "Q": 12, "K": 13, "A": 14}.get(raw)
            if rank is None and raw.isdigit():
                rank = int(raw)
            if rank is not None:
                latest_owo_hl_cards[message.channel.id] = {"rank": rank, "text": raw, "message_id": message.id}
        return

    # メッセージ受信ログ
    print(f"受信メッセージ: {message.content}")

    # あうを検知
    if pattern.search(message.content):

        try:
            amount = random.randint(1, 1000)
            await message.channel.send(embed=make_au_message(message.author, amount), view=AuPaymentView(message.author.id, amount))

            print("あうを検知して返信しました！")

        except Exception:
            print("[REPLY ERROR]")
            traceback.print_exc()

    # MINESだけは先頭の . を省略しても起動できるようにする
    # 例: mine all 3 1 / mine 250000 3 1
    original_content = message.content
    if re.match(r"^o\s+hl(?:\s|$)", original_content, re.IGNORECASE):
        message.content = "." + original_content
    if re.match(r"^mine(?:\s|$)", original_content, re.IGNORECASE):
        message.content = "." + original_content

    try:
        # ほかのコマンドも動かす
        await bot.process_commands(message)
    finally:
        message.content = original_content


# ==================================================
# 基本設定
# ==================================================

TOKEN = os.getenv("DISCORD_TOKEN")
OWNER_USER_ID = 1325449934236942392
OWNER_ROLE_NAME = "owner"

STARTING_SCORE = 1000
MAX_LOGS = 10000
LOG_CHANNEL_ID = 1561184711571939438

SCORES_FILE = Path("balances.json")
POSITIONS_FILE = Path("slot_positions.json")
SLOT_LOGS_FILE = Path("slot_logs.json")
LOG_CONFIG_FILE = Path("log_config.json")
COIN_LOGS_FILE = Path("coin_logs.json")
SETTINGS_FILE = Path("server_settings.json")
DAILY_FILE = Path("daily_logs.json")
GUESS_FILE = Path("guess_data.json")
JACKPOT_FILE = Path("jackpot_data.json")
# RenderのPersistent Diskを /data にマウントし、DATA_DIR=/data を設定すると再デプロイ後も保持される
AU_WHITELIST_FILE = Path(os.getenv("DATA_DIR", ".")) / "au_whitelist.json"

DAILY_REWARD = 10000
DAILY_STREAK_BONUS = 100
JST = timezone(timedelta(hours=9))

SYMBOLS = ["🍒", "🍋", "⭐", "🔔", "7️⃣", "💣", "JP"]


PAYOUTS = {
    "🍒": 5,
    "🍋": 8,
    "🔔": 10,
    "⭐": 25,
    "7️⃣": 45,
    "💣": 35,
    "JP": 75,
}


CUSTOM_EMOJI_NAMES = {
    "⭐": "emoji_12",
    "🍋": "emoji_13",
    "🔔": "emoji_14",
    "🍒": "emoji_15",
    "7️⃣": "emoji_16",
    "💣": "emoji_19",
}


LANE_PATTERNS = [
    ["🍒", "🍋", "💣", "🔔", "7️⃣", "JP"],
    ["⭐", "🍒", "💣", "🍋", "🔔", "7️⃣"],
    ["💣", "7️⃣", "🍋", "JP", "🍒", "🔔"],
]


DEFAULT_WEIGHTS = {
    "🍒": 20,
    "🍋": 20,
    "⭐": 20,
    "🔔": 20,
    "7️⃣": 20,
    "💣": 20,
    "JP": 5,
}


DEFAULT_SERVER_SETTINGS = {
    "min_bet": 1,
    "weights": DEFAULT_WEIGHTS.copy(),
    "payouts": PAYOUTS.copy(),
    "bet_limits": {},
    "slot_permission": "everyone",
    "maintenance": False,
    "emoji_mode": "custom",
    "mine_sizes": [3, 4],
    "mine_base_multiplier": 0.85,
    "th_rock_chance": 50,
    "th_diamond_chance": 70,
    "th_chest_chance": 25,
    "th_green_min_multiplier": 9,
    "th_green_max_multiplier": 15,
    "th_diamond_payouts": {"small": 5, "medium": 15, "big": 75},
    "th_chest_payout": 150,
    "hl_card_mode": "photo",
    "bj_card_mode": "emoji",
}
# ==================================================
# 数字カスタム絵文字（0〜9）
# ==================================================

NUMBER_EMOJIS = {
    0: "<:0_:1564500720936427590>",
    1: "<:1_:1564500738808225812>",
    2: "<:2_:1564500764758646834>",
    3: "<:3_:1564500782492028958>",
    4: "<:4_:1564500797889454080>",
    5: "<:5_:1564500816658829312>",
    6: "<:6_:1564500833775788133>",
    7: "<:7_:1564500859595915334>",
    8: "<:8_:1564500891284021261>",
    9: "<:9_:1564500923068448798>",
}

def number_emoji(value):
    return "".join(
        NUMBER_EMOJIS[int(char)] if char.isdigit() else char
        for char in str(value)
    )
# ==================================================
# 金額表示
# ==================================================

def money(amount):
    amount = int(amount)
    if amount < 0:
        return f"-OWO {abs(amount):,}"
    return f"OWO {amount:,}"

def money_change(amount):
    amount = int(amount)
    if amount > 0:
        return f"+OWO {amount:,}"
    if amount < 0:
        return f"-OWO {abs(amount):,}"
    return "±OWO 0"

def parse_money_text(value):
    value = str(value).strip()
    value = value.replace("OWO", "").replace("MTC", "").replace("$", "").replace(",", "").replace(" ", "")
    if value.startswith("＋"):
        value = "+" + value[1:]
    return int(value)

# ==================================================
# JSON / Turso Turso 共通保存
# ==================================================

DATABASE_JSON_TABLE = "bot_json_data"

def pooled_connection():
    return connect()


def _ensure_json_table(cursor):
    cursor.execute(
        """
        CREATE TABLE IF NOT EXISTS bot_json_data (
            data_key TEXT PRIMARY KEY,
            payload TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
        """
    )


def load_json(path, default):
    """Load application state exclusively from the Turso JSON store."""
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is required; local JSON storage is disabled.")

    data_key = str(path)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                _ensure_json_table(cursor)
                cursor.execute(
                    "SELECT payload FROM bot_json_data WHERE data_key = ?",
                    (data_key,),
                )
                row = cursor.fetchone()
                if row is not None:
                    print(f"[TURSO] Loaded: {data_key}")
                    return json.loads(row[0]) if isinstance(row[0], str) else row[0]

                # Initialize a missing Turso record from the code's default value.
                cursor.execute(
                    """
                    INSERT INTO bot_json_data (data_key, payload)
                    VALUES (?, ?)
                    ON CONFLICT (data_key) DO NOTHING
                    """,
                    (data_key, json.dumps(default, ensure_ascii=False)),
                )
                print(f"[TURSO] Initialized: {data_key}")
                return default
    except Exception:
        print(f"[TURSO LOAD ERROR] {data_key}")
        traceback.print_exc()
        raise


def save_json(path, data):
    """Persist application state exclusively to the Turso JSON store."""
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is required; local JSON storage is disabled.")

    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                _ensure_json_table(cursor)
                cursor.execute(
                    """
                    INSERT INTO bot_json_data (data_key, payload, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT (data_key)
                    DO UPDATE SET
                        payload = EXCLUDED.payload,
                        updated_at = CURRENT_TIMESTAMP
                    """,
                    (str(path), json.dumps(data, ensure_ascii=False)),
                )
        print(f"[TURSO] Saved: {path}")
    except Exception:
        print(f"[TURSO SAVE ERROR] {path}")
        traceback.print_exc()
        raise

# ==================================================
scores = load_json(SCORES_FILE, {})
slot_positions = load_json(POSITIONS_FILE, {})
slot_logs = load_json(SLOT_LOGS_FILE, [])
log_configs = load_json(LOG_CONFIG_FILE, {})
coin_logs = load_json(COIN_LOGS_FILE, [])
server_settings = load_json(SETTINGS_FILE, {})
daily_data = load_json(DAILY_FILE, {})
guess_data = load_json(GUESS_FILE, {})
jackpot_data = load_json(JACKPOT_FILE, {"pool": 10000})
au_whitelist = set(str(user_id) for user_id in load_json(AU_WHITELIST_FILE, []))
AU_SETTINGS_FILE = Path(os.getenv("DATA_DIR", ".")) / "au_settings.json"
AU_TIMEOUTS_FILE = Path(os.getenv("DATA_DIR", ".")) / "au_timeout_records.json"
AU_DEBT_FILE = Path(os.getenv("DATA_DIR", ".")) / "au_debt_records.json"
au_settings = load_json(AU_SETTINGS_FILE, {})
au_timeout_records = load_json(AU_TIMEOUTS_FILE, {})
au_debt_records = load_json(AU_DEBT_FILE, {})
AU_TIMEOUT_TASKS = {}


def get_au_debt_record(guild_id, user_id):
    guild_data = au_debt_records.setdefault(str(guild_id), {})
    record = guild_data.setdefault(str(user_id), {
        "billed": 0,
        "paid": 0,
        "unpaid": 0,
        "bill_count": 0,
    })
    for key in ("billed", "paid", "unpaid", "bill_count"):
        try:
            record[key] = max(0, int(record.get(key, 0)))
        except (TypeError, ValueError):
            record[key] = 0
    return record


def record_au_charge(guild_id, user_id, amount):
    record = get_au_debt_record(guild_id, user_id)
    amount = max(0, int(amount))
    record["billed"] += amount
    record["unpaid"] += amount
    record["bill_count"] += 1
    save_json(AU_DEBT_FILE, au_debt_records)


def record_au_payment(guild_id, user_id, amount):
    record = get_au_debt_record(guild_id, user_id)
    amount = max(0, int(amount))
    paid_now = min(amount, record["unpaid"])
    record["paid"] += paid_now
    record["unpaid"] -= paid_now
    save_json(AU_DEBT_FILE, au_debt_records)
    return paid_now


def get_au_guild_debt_totals(guild_id):
    guild_data = au_debt_records.get(str(guild_id), {})
    totals = {"billed": 0, "paid": 0, "unpaid": 0, "bill_count": 0}
    for user_record in guild_data.values():
        for key in totals:
            try:
                totals[key] += max(0, int(user_record.get(key, 0)))
            except (TypeError, ValueError, AttributeError):
                pass
    return totals


def get_au_settings(guild_id):
    key = str(guild_id)
    config = au_settings.setdefault(key, {})
    config.setdefault("enabled", True)
    config.setdefault("timeout_enabled", False)
    config.setdefault("timeout_seconds", 60)
    config.setdefault("charge_limit", 1000)
    config.setdefault("show_charge_extremes", False)
    config.setdefault("charge_min", None)
    config.setdefault("charge_max", None)
    config.setdefault("timeout_exempt_channels", [])
    # 旧版の全サーバー共通ホワイトリストを初回だけ引き継ぐ
    config.setdefault("whitelist", sorted(au_whitelist, key=int))
    if not isinstance(config.get("whitelist"), list):
        config["whitelist"] = []
    if not isinstance(config.get("timeout_exempt_channels"), list):
        config["timeout_exempt_channels"] = []
    config["timeout_exempt_channels"] = sorted(
        set(str(x) for x in config["timeout_exempt_channels"] if str(x).isdigit()),
        key=int,
    )
    for stat_key in ("charge_min", "charge_max"):
        try:
            config[stat_key] = None if config.get(stat_key) is None else max(1, int(config[stat_key]))
        except (TypeError, ValueError):
            config[stat_key] = None
    try:
        config["timeout_seconds"] = max(1, min(86400, int(config.get("timeout_seconds", 60))))
    except (TypeError, ValueError):
        config["timeout_seconds"] = 60
    try:
        config["charge_limit"] = max(1, min(1000000, int(config.get("charge_limit", 1000))))
    except (TypeError, ValueError):
        config["charge_limit"] = 1000
    save_json(AU_SETTINGS_FILE, au_settings)
    return config


async def au_timeout_release_task(guild_id, user_id, release_at, discord_until):
    record_key = f"{guild_id}:{user_id}"
    try:
        wait_seconds = max(0, float(release_at) - datetime.now(timezone.utc).timestamp())
        await asyncio.sleep(wait_seconds)

        guild = bot.get_guild(int(guild_id))
        if guild is None:
            try:
                guild = await bot.fetch_guild(int(guild_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

        member = guild.get_member(int(user_id))
        if member is None:
            try:
                member = await guild.fetch_member(int(user_id))
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                return

        current_until = member.timed_out_until
        if current_until is not None:
            expected = datetime.fromtimestamp(float(discord_until), timezone.utc)
            # Botが設定したタイムアウトのままの場合だけ解除する。
            # 管理者が手動で解除・延長した場合は上書きしない。
            if abs((current_until - expected).total_seconds()) <= 10:
                await member.timeout(None, reason="あう検知の設定時間が経過したため自動解除")

    except asyncio.CancelledError:
        raise
    except Exception:
        print(f"[AU TIMEOUT RELEASE ERROR] guild={guild_id} user={user_id}")
        traceback.print_exc()
    finally:
        au_timeout_records.pop(record_key, None)
        save_json(AU_TIMEOUTS_FILE, au_timeout_records)
        AU_TIMEOUT_TASKS.pop(record_key, None)


def schedule_au_timeout_release(guild_id, user_id, release_at, discord_until):
    record_key = f"{guild_id}:{user_id}"
    old_task = AU_TIMEOUT_TASKS.get(record_key)
    if old_task and not old_task.done():
        old_task.cancel()
    AU_TIMEOUT_TASKS[record_key] = asyncio.create_task(
        au_timeout_release_task(guild_id, user_id, release_at, discord_until)
    )


async def restore_au_timeout_tasks():
    # 再起動・再デプロイ後も、保存済みの解除予定を復元する。
    for record_key, record in list(au_timeout_records.items()):
        try:
            guild_id, user_id = record_key.split(":", 1)
            schedule_au_timeout_release(
                guild_id,
                user_id,
                float(record["release_at"]),
                float(record["discord_until"]),
            )
        except (KeyError, TypeError, ValueError):
            print(f"[AU TIMEOUT] 不正な解除記録を削除: {record_key}")
            au_timeout_records.pop(record_key, None)
    save_json(AU_TIMEOUTS_FILE, au_timeout_records)


async def apply_au_timeout(member, seconds):
    guild_id = str(member.guild.id)
    user_id = str(member.id)
    record_key = f"{guild_id}:{user_id}"

    if record_key in au_timeout_records:
        return False, "このメンバーには既にあう検知のタイムアウトが設定されています。"

    bot_member = member.guild.me
    if bot_member is None or not bot_member.guild_permissions.moderate_members:
        return False, "Botに「メンバーをタイムアウト」の権限がありません。"
    if member.top_role >= bot_member.top_role:
        return False, "Botより上位または同じロールのメンバーにはタイムアウトを設定できません。"

    now = datetime.now(timezone.utc)
    # Discord APIの最短時間制限を避けるため、Discord側は1時間に設定し、
    # 指定秒数後にBotが自動解除する。
    discord_expiry = now + timedelta(seconds=max(3600, int(seconds) + 60))
    release_at = now.timestamp() + int(seconds)

    try:
        await member.timeout(discord_expiry, reason=f"あう検知（設定時間: {seconds}秒）")
        au_timeout_records[record_key] = {
            "release_at": release_at,
            "discord_until": discord_expiry.timestamp(),
        }
        save_json(AU_TIMEOUTS_FILE, au_timeout_records)
        schedule_au_timeout_release(
            guild_id, user_id, release_at, discord_expiry.timestamp()
        )
        return True, None
    except discord.Forbidden:
        return False, "権限不足でタイムアウトできませんでした。"
    except discord.HTTPException:
        return False, "Discord側でエラーが発生し、タイムアウトできませんでした。"

DAILY_LOCK = asyncio.Lock()
GUESS_LOCKS = {}

def get_jackpot_pool():
    if "pool" not in jackpot_data:
        jackpot_data["pool"] = 10000
        save_json(JACKPOT_FILE, jackpot_data)
    return int(jackpot_data["pool"])

def add_jackpot_pool(amount):
    current = get_jackpot_pool()
    jackpot_data["pool"] = current + int(amount)
    save_json(JACKPOT_FILE, jackpot_data)
    return jackpot_data["pool"]

def reset_jackpot_pool(amount=10000):
    jackpot_data["pool"] = int(amount)
    save_json(JACKPOT_FILE, jackpot_data)

def refresh_scores_from_neon():
    """OWO残高はWebとBotで共通のweb_owo_balancesを正本にする。"""
    return True


def get_score(user_id):
    """Webと共有するOWO残高を接続プールから取得する。"""
    user_id = str(user_id)
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is required; OWO balance reads are disabled.")
    try:
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "INSERT INTO web_owo_balances (user_id, balance) VALUES (?, 0) "
                    "ON CONFLICT (user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id = ?", (user_id,))
                row = cursor.fetchone()
                amount = int(row[0] or 0)
        scores[user_id] = amount
        return amount
    except Exception:
        print(f"[OWO BALANCE READ ERROR] user_id={user_id}")
        traceback.print_exc()
        raise


def set_score(user_id, amount):
    """Webと共有するOWO残高を更新する。"""
    user_id = str(user_id)
    amount = int(amount)
    if amount < 0:
        raise ValueError("OWO balance cannot be negative.")
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is required; OWO balance writes are disabled.")
    try:
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO web_owo_balances (user_id, balance, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id)
                    DO UPDATE SET balance = EXCLUDED.balance, updated_at = CURRENT_TIMESTAMP
                    """,
                    (user_id, amount),
                )
        scores[user_id] = amount
    except Exception:
        print(f"[OWO BALANCE SAVE ERROR] user_id={user_id}")
        traceback.print_exc()
        raise

# ==================================================
# オーナー専用 payment コマンド
# !payment @ユーザー 金額 / !payment @ユーザー -金額
# ==================================================

@bot.command(name="payment")
async def payment_command(ctx: commands.Context, member: discord.Member, amount: str):
    if ctx.author.id != OWNER_USER_ID:
        await ctx.send("❌ このコマンドを使えるのはBotオーナー本人だけです。")
        return
    if ctx.guild is None:
        await ctx.send("サーバー内で使用してください。")
        return
    if member.bot:
        await ctx.send("Botの残高は変更できません。")
        return
    try:
        change = parse_money_text(amount)
    except (TypeError, ValueError):
        await ctx.send("金額を正しく指定してください。例：`!payment @ユーザー 1000`")
        return
    if change == 0:
        await ctx.send("金額は0以外を指定してください。")
        return
    try:
        before, after = web_update_owo_score(member.id, change=change)
    except ValueError:
        before = web_read_owo_score(member.id)
        await ctx.send(f"❌ OWO残高不足で減額できません。現在の残高：**{before:,} OWO**")
        return
    except Exception:
        traceback.print_exc()
        await ctx.send("❌ TursoのOWO残高を更新できませんでした。")
        return
    record_coin({
        "type": "owner_payment_owo",
        "currency": "OWO",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": ctx.guild.id,
        "user_id": str(member.id),
        "username": str(member),
        "amount": change,
        "before": before,
        "after": after,
        "operator_id": str(ctx.author.id),
    })
    action = "増加" if change > 0 else "減少"
    await ctx.send(
        f"✅ {member.mention} のOWOスコアを **{abs(change):,} OWO** {action}しました。\n"
        f"変更額：**{change:+,} OWO**\n"
        f"変更前：**{before:,} OWO**\n"
        f"変更後：**{after:,} OWO**"
    )

GLOBAL_GAME_SETTINGS_KEY = "__global_game_settings__"


def get_server_settings(guild_id=None):
    """
    全サーバー共通のゲーム設定を返す。
    旧server_settings.jsonのサーバー別設定は初回だけ共通設定へ移行する。
    """
    current = server_settings.get(GLOBAL_GAME_SETTINGS_KEY)

    if not isinstance(current, dict):
        current = json.loads(json.dumps(DEFAULT_SERVER_SETTINGS, ensure_ascii=False))
        migrated_keys = set()

        # 既存のサーバー別設定から、初期値ではない値を共通設定へ移行する。
        # 同じ項目が複数サーバーで異なる場合は、先に保存されていた値を採用する。
        for legacy_key, legacy_settings in server_settings.items():
            if legacy_key == GLOBAL_GAME_SETTINGS_KEY or not isinstance(legacy_settings, dict):
                continue

            for key, value in legacy_settings.items():
                if key in DEFAULT_SERVER_SETTINGS:
                    if value != DEFAULT_SERVER_SETTINGS[key] and key not in migrated_keys:
                        current[key] = value
                        migrated_keys.add(key)
                elif isinstance(value, dict):
                    target = current.setdefault(key, {})
                    if isinstance(target, dict):
                        for nested_key, nested_value in value.items():
                            target.setdefault(nested_key, nested_value)
                    else:
                        current[key] = value
                else:
                    current.setdefault(key, value)

        server_settings[GLOBAL_GAME_SETTINGS_KEY] = current

    for key, value in DEFAULT_SERVER_SETTINGS.items():
        if key not in current:
            current[key] = json.loads(json.dumps(value, ensure_ascii=False))

    if not isinstance(current.get("weights"), dict):
        current["weights"] = DEFAULT_WEIGHTS.copy()
    for symbol in SYMBOLS:
        current["weights"].setdefault(symbol, DEFAULT_WEIGHTS[symbol])

    if not isinstance(current.get("payouts"), dict):
        current["payouts"] = PAYOUTS.copy()
    for symbol in SYMBOLS:
        try:
            current["payouts"][symbol] = max(0, int(current["payouts"].get(symbol, PAYOUTS.get(symbol, 0))))
        except (TypeError, ValueError):
            current["payouts"][symbol] = PAYOUTS.get(symbol, 0)
    PAYOUTS.update(current["payouts"])

    if not isinstance(current.get("bet_limits"), dict):
        current["bet_limits"] = {}

    try:
        current["min_bet"] = max(0, int(current.get("min_bet", 1)))
    except (TypeError, ValueError):
        current["min_bet"] = 1

    if not isinstance(current.get("mine_sizes"), list):
        current["mine_sizes"] = [3, 4]
    current["mine_sizes"] = [x for x in current["mine_sizes"] if x in (3, 4)] or [3, 4]
    try:
        current["mine_base_multiplier"] = min(5.0, max(0.01, float(current.get("mine_base_multiplier", 0.85))))
    except (TypeError, ValueError):
        current["mine_base_multiplier"] = 0.85

    for key, default in (("th_rock_chance", 50), ("th_diamond_chance", 70), ("th_chest_chance", 25)):
        try:
            current[key] = min(100, max(0, int(current.get(key, default))))
        except (TypeError, ValueError):
            current[key] = default

    for key, default in (("th_green_min_multiplier", 9), ("th_green_max_multiplier", 15), ("th_chest_payout", 150)):
        try:
            current[key] = min(10000, max(1, int(current.get(key, default))))
        except (TypeError, ValueError):
            current[key] = default
    if current["th_green_max_multiplier"] < current["th_green_min_multiplier"]:
        current["th_green_max_multiplier"] = current["th_green_min_multiplier"]

    if not isinstance(current.get("th_diamond_payouts"), dict):
        current["th_diamond_payouts"] = {"small": 5, "medium": 15, "big": 75}
    for key, default in (("small", 5), ("medium", 15), ("big", 75)):
        try:
            current["th_diamond_payouts"][key] = min(10000, max(1, int(current["th_diamond_payouts"].get(key, default))))
        except (TypeError, ValueError):
            current["th_diamond_payouts"][key] = default

    if current.get("emoji_mode") not in ("unicode", "custom"):
        current["emoji_mode"] = "unicode"

    for key, default_mode in (("hl_card_mode", "photo"), ("bj_card_mode", "emoji")):
        if current.get(key) not in ("emoji", "photo"):
            current[key] = default_mode

    save_json(SETTINGS_FILE, server_settings)
    return current


def save_server_settings(guild_id=None):
    # guild_idは互換性のため受け取るが、保存先は常に全サーバー共通。
    save_json(SETTINGS_FILE, server_settings)

# ==================================================
# 賭け金の入力処理
# ==================================================

def resolve_bet(user_id, bet_text):
    bet_text = str(bet_text).strip()
    if bet_text.casefold() == "all":
        return get_score(user_id)

    try:
        return int(bet_text)
    except (TypeError, ValueError):
        return None

# ==================================================
# ★ ここにジャックポット判定用の関数を置く
# ==================================================

def check_jackpot(bet_amount):
    if 1 <= bet_amount <= 9:
        chance = 10000
    elif 10 <= bet_amount <= 99:
        chance = 2500
    elif 100 <= bet_amount <= 499:
        chance = 500
    elif bet_amount >= 500:
        chance = 1  # 500以上ならいくらであっても 1/250
    else:
        chance = None

    if chance is None:
        return False

    return random.randint(1, chance) == 1


# ==================================================
# 権限チェック
# ==================================================

def is_owner_user(user):
    return getattr(user, "id", None) == OWNER_USER_ID

def has_owner_role(member):
    if not isinstance(member, discord.Member):
        return False
    return any(
        role.name.lower() == OWNER_ROLE_NAME.lower()
        for role in member.roles
    )

def is_admin(member):
    return (
        isinstance(member, discord.Member)
        and member.guild_permissions.administrator
    )

def is_admin_or_owner(member):
    return is_owner_user(member)

def can_use_slot(member, settings):
    if is_admin(member):
        return True, None

    if settings.get("maintenance", False):
        return False, "現在メンテナンス中です。"

    permission = settings.get("slot_permission", "everyone")

    if permission == "admin":
        return False, "現在、スロットは管理者のみ利用できます。"

    if permission == "owner" and not has_owner_role(member):
        return False, f"`{OWNER_ROLE_NAME}` ロールを持つメンバーのみ利用できます。"

    return True, None

async def require_owner(interaction):
    if is_owner_user(interaction.user):
        return True

    message = "🚫Only Minatan can use this command."

    if interaction.response.is_done():
        await interaction.followup.send(message, ephemeral=True)
    else:
        await interaction.response.send_message(message, ephemeral=True)

    return False

# ==================================================
# 絵柄の表示処理
# ==================================================

def find_custom_emoji(guild, symbol):
    if guild is None:
        return None

    emoji_name = CUSTOM_EMOJI_NAMES.get(symbol)
    if not emoji_name:
        return None

    for emoji in guild.emojis:
        if emoji.name == emoji_name:
            return emoji

    return None

def display_symbol(symbol, guild, settings):
    if symbol == "JP":
        return "<:emoji_20:1565598463154982972>"
    if settings.get("emoji_mode", "unicode") == "custom":
        custom_emoji = find_custom_emoji(guild, symbol)
        if custom_emoji is not None:
            return str(custom_emoji)
    return symbol


def grid_text(grid, guild=None, settings=None):
    if settings is None:
        settings = DEFAULT_SERVER_SETTINGS

    lines = []
    for row in grid:
        displayed_row = [
            number_emoji(symbol)
            if str(symbol).isdigit()
            else display_symbol(symbol, guild, settings)
            for symbol in row
        ]
        lines.append("|" + "|".join(displayed_row) + "|")

    return "\n".join(lines)


def get_display_mode_name(settings):
    if settings.get("emoji_mode", "unicode") == "custom":
        return "サーバーのカスタム絵文字"
    return "通常の絵文字"

def get_custom_emoji_status(guild):
    found = []
    missing = []

    for symbol in SYMBOLS:
        if symbol == "JP":
            continue
        emoji_name = CUSTOM_EMOJI_NAMES.get(symbol)
        emoji = find_custom_emoji(guild, symbol)
        if emoji:
            found.append(f"{symbol} → {emoji_name}")
        else:
            missing.append(f"{symbol} → {emoji_name}")

    return found, missing

def get_weights_text(weights):
    return "\n".join(
        f"{symbol}：{int(weights.get(symbol, 0))}"
        for symbol in SYMBOLS
    )

# ==================================================
# スロット盤面生成
# ==================================================

def weighted_symbol_order(weights):
    remaining = SYMBOLS.copy()
    result = []

    while remaining:
        available_weights = []

        for symbol in remaining:
            try:
                weight = max(0, int(weights.get(symbol, 0)))
            except (TypeError, ValueError):
                weight = 0
            available_weights.append(weight)

        if sum(available_weights) <= 0:
            chosen = random.choice(remaining)
        else:
            chosen = random.choices(
                remaining,
                weights=available_weights,
                k=1,
            )[0]

        result.append(chosen)
        remaining.remove(chosen)

    return result

def make_grid(positions, weights):
    columns = []

    for index in range(3):
        pattern = weighted_symbol_order(weights)

        try:
            position = int(positions[index]) % len(pattern)
        except (IndexError, TypeError, ValueError):
            position = 0

        rotated = pattern[position:] + pattern[:position]
        columns.append(rotated[:3])

    return [
        [columns[column][row] for column in range(3)]
        for row in range(3)
    ]

def get_paylines(grid, line_choice):
    if len(grid) < 3:
        return []
    
    paylines = []
    if line_choice >= 1:
        paylines.append([grid[1][0], grid[1][1], grid[1][2]])
        
    if line_choice >= 2:
        paylines.append([grid[0][0], grid[0][1], grid[0][2]])
        paylines.append([grid[2][0], grid[2][1], grid[2][2]])
        
    if line_choice >= 3:
        paylines.append([grid[0][0], grid[1][1], grid[2][2]])
        paylines.append([grid[2][0], grid[1][1], grid[0][2]])
        
    return paylines

# ==================================================
# Bot本体
# ==================================================

intents = discord.Intents.default()
intents.message_content = True
intents.members = True

bot = commands.Bot(
    command_prefix=["!", "."],
    intents=intents,
    help_command=None,
    case_insensitive=True,
)

@bot.event
async def on_ready():
    if not bot.get_cog("OwoDeposit"):
        try:
            await bot.load_extension("owo_deposit")
            print("OWO score panel extension loaded")
        except Exception:
            print("[OWO EXTENSION LOAD ERROR]")
            traceback.print_exc()
    print(f"ログイン成功: {bot.user} ({bot.user.id})")
    print(f"固定ログチャンネルID: {LOG_CHANNEL_ID}")
    print(f"オーナー専用ID: {OWNER_USER_ID}")

    try:
        # コマンドはグローバル登録に一本化する。
        # 過去に複製されたサーバー限定コマンドを削除してからグローバル同期する。
        duplicate_guild_ids = (
            1553043298023637122,
            1573260159403294793,
            1573260415474073660,
        )
        for guild_id in duplicate_guild_ids:
            guild_ref = discord.Object(id=guild_id)
            bot.tree.clear_commands(guild=guild_ref)
            cleared = await bot.tree.sync(guild=guild_ref)
            print(f"[SLASH CLEANUP] guild {guild_id}: {len(cleared)} guild-only commands remain")
        synced = await bot.tree.sync()
        print(f"グローバルスラッシュコマンド同期: {len(synced)}個")
    except Exception:
        print("[SLASH SYNC ERROR]")
        traceback.print_exc()

    for guild_key, game in guess_data.items():
        try:
            guild = bot.get_guild(int(guild_key))
            if guild is None:
                continue

            channel = guild.get_channel(int(game.get("channel_id", 0)))
            if channel is None or not isinstance(channel, discord.TextChannel):
                continue

            await set_guess_channel_locked(
                channel,
                locked=not bool(game.get("active", False)),
            )
        except Exception:
            print("[GUESS RESTORE ERROR]")
            traceback.print_exc()

    # 残高の自動復旧は行わない。残高の正本は常にTurso。
                
@bot.event
async def on_message(message):
    print(
        f"[MESSAGE] guild={message.guild.id if message.guild else 'DM'} "
        f"channel={message.channel.id} "
        f"user={message.author} "
        f"content={message.content[:150]}"
    )
    # Botのメッセージはここで終了（上の大量メンション検知だけ実施）
    if message.author.bot:
        return

    # 複数のBotプロセス／再受信で同じメッセージに二重返信しないよう、
    # Turso上でDiscord message IDを一意に確保する。
    if message.guild is not None and pattern.search(message.content):
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS au_detection_events (
                            message_id BIGINT PRIMARY KEY,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    cursor.execute(
                        "INSERT INTO au_detection_events (message_id) VALUES (?) ON CONFLICT DO NOTHING RETURNING message_id",
                        (message.id,),
                    )
                    is_first_detection = cursor.fetchone() is not None
            if not is_first_detection:
                print(f"[AU DUPLICATE IGNORED] message_id={message.id}")
                return
        except Exception:
            print("[AU DEDUPE ERROR]")
            traceback.print_exc()
            return

        config = get_au_settings(message.guild.id)
        user_id = str(message.author.id)

        if config.get("enabled", True) and user_id not in config.get("whitelist", []):
            charge_limit = max(1, min(1000000, int(config.get("charge_limit", 1000))))
            amount = random.randint(1, charge_limit)
            try:
                record_au_charge(message.guild.id, message.author.id, amount)
                previous_min = config.get("charge_min")
                previous_max = config.get("charge_max")
                config["charge_min"] = amount if previous_min is None else min(int(previous_min), amount)
                config["charge_max"] = amount if previous_max is None else max(int(previous_max), amount)
                save_json(AU_SETTINGS_FILE, au_settings)

                charge_stats = None
                if config.get("show_charge_extremes", False):
                    charge_stats = {
                        "min": config["charge_min"],
                        "max": config["charge_max"],
                    }
                await message.channel.send(
                    embed=make_au_message(
                        message.author, amount, charge_stats=charge_stats
                    ),
                    view=AuPaymentView(message.guild.id, message.author.id, amount),
                )
                print("[AU DETECTED] あうを検知しました")

                if (
                    config.get("timeout_enabled", False)
                    and str(message.channel.id) not in config.get("timeout_exempt_channels", [])
                    and isinstance(message.author, discord.Member)
                ):
                    seconds = max(1, min(86400, int(config.get("timeout_seconds", 60))))
                    success, error_message = await apply_au_timeout(message.author, seconds)
                    if success:
                        await message.channel.send(
                            f"⏱️ {message.author.mention} を **{seconds}秒間** タイムアウトしました。"
                        )
                    else:
                        print(f"[AU TIMEOUT] {error_message}")
            except Exception:
                print("[AU DETECTION ERROR]")
                traceback.print_exc()

    # 同じDiscordコマンドを複数のBotプロセスが受信しても、1回だけ実行する。
    command_ctx = await bot.get_context(message)
    if command_ctx.command is not None:
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS mbot_processed_discord_commands (
                            message_id TEXT PRIMARY KEY,
                            processed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    cursor.execute(
                        "INSERT INTO mbot_processed_discord_commands(message_id) VALUES (?) ON CONFLICT DO NOTHING RETURNING message_id",
                        (str(message.id),),
                    )
                    if cursor.fetchone() is None:
                        print(f"[COMMAND DEDUPE] duplicate ignored: {message.id}")
                        return
        except Exception:
            print("[COMMAND DEDUPE ERROR] Processing command normally.")
            traceback.print_exc()

    # 既存機能
    await process_guess_message(message)
    await bot.process_commands(message)

@bot.event
async def on_disconnect():
    print("[BOT] Discordから切断")

@bot.event
async def on_resumed():
    print("[BOT] Discordに再接続")

# ==================================================
# エラーハンドラー
# ==================================================

@bot.event
async def on_command_error(ctx, error):
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.MissingRequiredArgument):
        command_name = ctx.command.name if ctx.command else ""
        missing_name = error.param.name

        # コマンドごとに、足りない項目を分かりやすく案内する
        if command_name == "give":
            if missing_name == "member":
                message = "送金相手が足りないよ！\n使い方：`.give @相手 金額`\n例：`.give @user 100`"
            else:
                message = "送金する金額が足りないよ！\n使い方：`.give @相手 金額`\n例：`.give @user 100`"
        elif command_name == "th":
            if missing_name == "bet":
                message = "賭け金が足りないよ！\n使い方：`.th 賭け金 1〜9`\n例：`.th 100 3`"
            else:
                message = "レーン番号が足りないよ！1〜9の番号を入力してね。\n例：`.th 100 3`"
        else:
            argument_names = {
                "bet": "賭け金",
                "amount": "金額",
                "target": "相手",
                "user": "ユーザー",
                "member": "メンバー",
                "lane": "レーン番号",
                "color": "色",
                "choice": "選択肢",
                "reason": "理由",
                "message": "メッセージ",
            }
            missing_label = argument_names.get(missing_name, missing_name)
            message = (
                f"「{missing_label}」が足りないよ！\n"
                f"コマンド：`{ctx.prefix}{command_name}`"
            )

        await ctx.reply(message, mention_author=False)
        return

    if isinstance(error, commands.BadArgument):
        await ctx.reply(
            "入力内容が正しくないよ。数字やメンションを確認してね。",
            mention_author=False,
        )
        return

    if isinstance(error, commands.CommandOnCooldown):
        await ctx.reply(
            f"少し待ってね。あと {error.retry_after:.1f} 秒で使えるよ。",
            mention_author=False,
        )
        return

    print("[COMMAND ERROR]")
    traceback.print_exception(type(error), error, error.__traceback__)

    try:
        await ctx.reply(
            "コマンドの実行中にエラーが発生したよ。",
            mention_author=False,
        )
    except Exception:
        pass

@bot.tree.error
async def on_app_command_error(interaction, error):
    print("[SLASH COMMAND ERROR]")
    traceback.print_exception(type(error), error, error.__traceback__)

    message = "スラッシュコマンドの実行中にエラーが発生したよ。"

    try:
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception:
        pass

# ==================================================
# 固定ログチャンネル
# ==================================================

async def get_log_channel(guild):
    if guild is None:
        return None

    try:
        channel = bot.get_channel(LOG_CHANNEL_ID)

        if channel is None:
            channel = await bot.fetch_channel(LOG_CHANNEL_ID)

        if not isinstance(channel, discord.TextChannel):
            print("[LOG ERROR] 指定先がテキストチャンネルではありません。")
            return None

        me = channel.guild.me
        if me is None:
            print("[LOG ERROR] Botのサーバーメンバー情報を取得できません。")
            return None

        permissions = channel.permissions_for(me)

        if not permissions.view_channel or not permissions.send_messages:
            print("[LOG ERROR] ログチャンネルの閲覧または送信権限がありません。")
            return None

        return channel

    except discord.NotFound:
        print(f"[LOG ERROR] チャンネルが見つかりません: {LOG_CHANNEL_ID}")
    except discord.Forbidden:
        print("[LOG ERROR] ログチャンネルへのアクセスが拒否されました。")
    except discord.HTTPException:
        print("[LOG ERROR] ログチャンネルの取得に失敗しました。")
        traceback.print_exc()
    except Exception:
        print("[LOG ERROR] ログチャンネル取得中に予期しないエラー。")
        traceback.print_exc()

    return None

def record_slot(data):
    data.setdefault("timestamp", datetime.now(timezone.utc).timestamp())
    slot_logs.append(data)

    if len(slot_logs) > MAX_LOGS:
        del slot_logs[:-MAX_LOGS]

    save_json(SLOT_LOGS_FILE, slot_logs)

def record_coin(data):
    data.setdefault("timestamp", datetime.now(timezone.utc).timestamp())
    coin_logs.append(data)

    if len(coin_logs) > MAX_LOGS:
        del coin_logs[:-MAX_LOGS]

    save_json(COIN_LOGS_FILE, coin_logs)

# ==================================================
# 胴元システム
# ==================================================

def transfer_to_house(player_id, profit, guild_id=None, game="game"):
    player_id = int(player_id)
    profit = int(profit)

    if player_id == OWNER_USER_ID or profit == 0:
        return None

    owner_before = get_score(OWNER_USER_ID)
    owner_change = -profit
    owner_after = owner_before + owner_change

    set_score(OWNER_USER_ID, owner_after)

    record_coin({
        "type": "house_transfer",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": guild_id,
        "user_id": OWNER_USER_ID,
        "username": "owner",
        "player_id": player_id,
        "game": game,
        "player_profit": profit,
        "amount": owner_change,
        "before": owner_before,
        "after": owner_after,
    })

    print(
        f"[HOUSE] game={game} player={player_id} "
        f"player_profit={profit:+,} owner_change={owner_change:+,} "
        f"owner_balance={owner_after:,}"
    )

    return {
        "before": owner_before,
        "change": owner_change,
        "after": owner_after,
    }

async def send_slot_log(guild, embed):
    channel = await get_log_channel(guild)

    if channel is None:
        print("[SLOT LOG] メインサーバーの固定ログチャンネルを取得できず、送信できませんでした。")
        return

    try:
        if guild is not None:
            embed.add_field(
                name="プレイしたサーバー",
                value=f"{guild.name} (ID: {guild.id})",
                inline=False,
            )
        await channel.send(embed=embed)
        print(f"[SLOT LOG] メインサーバーへ送信成功: channel={channel.id}")
    except Exception:
        print("[SLOT LOG SEND ERROR]")
        traceback.print_exc()

async def send_coin_log(guild, embed):
    channel = await get_log_channel(guild)

    if channel is None:
        print("[COIN LOG] メインサーバーの固定ログチャンネルを取得できず、送信できませんでした。")
        return

    try:
        if guild is not None:
            embed.add_field(
                name="プレイしたサーバー",
                value=f"{guild.name} (ID: {guild.id})",
                inline=False,
            )
        await channel.send(embed=embed)
        print(f"[COIN LOG] メインサーバーへ送信成功: channel={channel.id}")
    except Exception:
        print("[COIN LOG SEND ERROR]")
        traceback.print_exc()

WIN_LOG_SETTING_KEY = "casino_win_log_channel_id"
BIG_WIN_LOG_CHANNEL_ID = 1579623047365791804
BIG_WIN_PAYOUT_THRESHOLD = 100000

def get_win_log_channel_id():
    """Discord版とWeb版で共有する勝利ログ送信先をTursoから取得する。"""
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS mbot_app_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                cursor.execute("SELECT setting_value FROM mbot_app_settings WHERE setting_key=?", (WIN_LOG_SETTING_KEY,))
                row = cursor.fetchone()
                return int(row[0]) if row and row[0] else LOG_CHANNEL_ID
    except Exception:
        print("[WIN LOG CONFIG ERROR] Could not read shared log channel; using default.")
        traceback.print_exc()
        return LOG_CHANNEL_ID

async def set_win_log_channel_id(channel_id):
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("CREATE TABLE IF NOT EXISTS mbot_app_settings (setting_key TEXT PRIMARY KEY, setting_value TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
            cursor.execute("INSERT INTO mbot_app_settings(setting_key, setting_value) VALUES (?, ?) ON CONFLICT(setting_key) DO UPDATE SET setting_value=EXCLUDED.setting_value, updated_at=CURRENT_TIMESTAMP", (WIN_LOG_SETTING_KEY, str(int(channel_id))))

def record_shared_win_feed(user, game, currency, bet, win_amount, net_result):
    """Discord/Web共通のゲーム結果をWIN FEEDへ保存する。"""
    if not TURSO_DATABASE_URL:
        return
    user = user if isinstance(user, dict) else {}
    user_id = str(user.get("id") or "")
    if not user_id or str(currency or "").upper() != "OWO" or int(net_result or 0) <= 0:
        return
    display_name = str(
        user.get("display_name") or user.get("global_name") or
        user.get("username") or user.get("name") or "Player"
    )[:80]
    currency = "OWO" if str(currency or "").upper() == "OWO" else "MTC"
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_game_activity (
                        activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        game_name TEXT NOT NULL,
                        currency TEXT NOT NULL,
                        bet BIGINT NOT NULL DEFAULT 0,
                        win_amount BIGINT NOT NULL DEFAULT 0,
                        net_result BIGINT NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                ensure_column(cursor, "web_game_activity", "activity_id INTEGER")
                ensure_column(cursor, "web_game_activity", "user_id TEXT NOT NULL DEFAULT ''")
                ensure_column(cursor, "web_game_activity", "display_name TEXT NOT NULL DEFAULT 'Player'")
                ensure_column(cursor, "web_game_activity", "game_name TEXT NOT NULL DEFAULT 'GAME'")
                ensure_column(cursor, "web_game_activity", "currency TEXT NOT NULL DEFAULT 'MTC'")
                ensure_column(cursor, "web_game_activity", "bet BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "win_amount BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "net_result BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP")
                cursor.execute("""
                    INSERT INTO web_game_activity
                        (user_id, display_name, game_name, currency, bet, win_amount, net_result)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                """, (
                    user_id, display_name, str(game or "GAME")[:80], currency,
                    max(0, int(bet or 0)), max(0, int(win_amount or 0)),
                    int(net_result or 0)
                ))
    except Exception:
        print("[WIN FEED SAVE ERROR]")
        traceback.print_exc()


async def send_win_log(guild, user, game, profit, payout, bet=None, details=""):
    """OWO以外のDiscordゲーム勝利ログは送信しない。"""
    # このDiscordコマンド経由のログはMTC専用のため、OWO ONLY設定では表示しない。
    return
    if int(profit) <= 0:
        return
    record_shared_win_feed(
        {"id": getattr(user, "id", None), "display_name": str(user)},
        game, "MTC", bet or 0, profit, profit
    )
    is_big_win = int(profit) >= BIG_WIN_PAYOUT_THRESHOLD
    channel_ids = [get_win_log_channel_id(), BIG_WIN_LOG_CHANNEL_ID] if is_big_win else [get_win_log_channel_id()]
    channels = []
    for channel_id in dict.fromkeys(channel_ids):
        channel = bot.get_channel(channel_id)
        if channel is None:
            try:
                channel = await bot.fetch_channel(channel_id)
            except Exception:
                print(f"[WIN LOG ERROR] Cannot fetch configured channel: {channel_id}")
                traceback.print_exc()
                continue
        channels.append((channel_id, channel))
    if not channels:
        return
    # コンパクトな緑色Embed。勝利時の純利益だけを表示する。
    win_emoji = "<:emoji_38:1579605247867752558>"
    try:
        embed = discord.Embed(
            description=f"**{game}**　+{int(profit):,}{win_emoji}",
            color=discord.Color.green(),
        )
        embed.set_author(
            name=str(user),
            icon_url=user.display_avatar.url if getattr(user, "display_avatar", None) else None,
        )
        for channel_id, channel in channels:
            await channel.send(embed=embed)
            print(f"[WIN LOG] sent game={game} channel={channel_id} user={user.id}")
    except Exception:
        print("[WIN LOG SEND ERROR]")
        traceback.print_exc()

def send_web_coin_log_sync(user, game, event, change, before, after, details="", payout=None):
    """勝利だけをCasino Win Logへ、それ以外のWebゲーム記録はMbot logsへ送る。"""
    token = TOKEN
    if not token:
        print("[WEB COIN LOG ERROR] DISCORD_TOKEN is missing.")
        return

    user_id = str(user.get("id") or "不明")
    currency = str(user.get("currency") or "$").upper()
    # Discord / Web のゲームログはOWOだけを対象にする。
    if currency != "OWO":
        return
    change = int(change)
    before = int(before)
    after = int(after)

    # Discordへ送るのと同じ結果データをWeb WIN FEEDにも保存する。
    detail_text = str(details or "")
    bet_match = re.search(r"(?:BET|投入|参加費|賭け金)\s*[:：]?\s*([0-9,]+)", detail_text, re.IGNORECASE)
    feed_bet = int(bet_match.group(1).replace(",", "")) if bet_match else max(0, -change)
    record_shared_win_feed(
        user, game, currency, feed_bet, max(0, change), change
    )

    # 払い戻し額ではなく、賭け金を差し引いた純増が正の場合だけ勝利扱い。
    win_events = {
        "FIN", "SAME成功", "山札終了", "プレイ精算", "精算", "WIN",
        "JPC払い出し", "JPC配当", "JPC WIN", "払い戻し",
        "ゲーム精算・払い戻し",
    }
    # 開始・参加費・投入などのイベントを除き、純増がプラスなら全ゲーム共通で勝利扱い。
    non_win_events = {
        "START", "開始", "ゲーム開始・参加費", "投入", "ベット", "BET",
        "LOSS", "LOSE", "敗北", "不当選", "JPC不当選",
    }
    is_win = str(event).strip() not in non_win_events and change > 0
    if is_win and TURSO_DATABASE_URL:
        try:
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS web_user_win_history (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            user_id TEXT NOT NULL,
                            game TEXT NOT NULL,
                            currency TEXT NOT NULL DEFAULT '$',
                            net_win BIGINT NOT NULL,
                            balance_after BIGINT NOT NULL,
                            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    cursor.execute("""
                        INSERT INTO web_user_win_history
                            (user_id, game, currency, net_win, balance_after)
                        VALUES (?, ?, ?, ?, ?)
                    """, (user_id, str(game)[:80], currency, change, after))
        except Exception:
            print("[WEB WIN HISTORY SAVE ERROR]")
            traceback.print_exc()
    is_big_win = is_win and change >= BIG_WIN_PAYOUT_THRESHOLD
    channel_ids = ([get_win_log_channel_id(), BIG_WIN_LOG_CHANNEL_ID] if is_big_win else ([get_win_log_channel_id()] if is_win else [LOG_CHANNEL_ID]))

    try:
        headers = {
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            "User-Agent": "DiscordBot (https://github.com/mmmmmminatan/-bot, 1.0)",
        }
        expected_guild_id = 1553043298023637122

        for channel_id in dict.fromkeys(channel_ids):
            channel_req = Request(
                f"https://discord.com/api/v10/channels/{channel_id}",
                headers=headers,
                method="GET",
            )
            with urlopen(channel_req, timeout=10) as response:
                channel_data = json.loads(response.read().decode("utf-8"))
            if str(channel_data.get("guild_id")) != str(expected_guild_id):
                print(f"[WEB COIN LOG ERROR] Channel guild mismatch: channel={channel_id} guild={channel_data.get('guild_id')}")
                continue

        if is_win:
            win_emoji = "<:emoji_39:1579939165854896288>" if currency == "OWO" else "<:emoji_38:1579605247867752558>"
            currency_suffix = "owo" if currency == "OWO" else "MTC"
            # 勝利ログにもDiscordユーザー名（メンション）を表示する。
            win_description = (
                f"**{str(game).upper()}**"
                f"\nユーザー：<@{user_id}>"
                f"\n{win_emoji} +{change:,}{currency_suffix}"
            )
            win_embed = {
                "description": win_description,
                "color": 0xFFD700 if is_big_win else 0x2ECC71,
            }
            payload_data = {"embeds": [win_embed]}
        else:
            payload_data = {
                "embeds": [{
                    "title": f"🎮 {game}｜{event}",
                    "description": (
                        f"ユーザー：<@{user_id}> (\u0060{user_id}\u0060)\n"
                        f"{str(details or '詳細なし')[:2500]}"
                    ),
                    "color": 0x5865F2,
                    "fields": [
                        {"name": "収支", "value": f"{change:+,} score", "inline": True},
                        {"name": "変更前", "value": f"{before:,}", "inline": True},
                        {"name": "変更後", "value": f"{after:,}", "inline": True},
                    ],
                }]
            }

        payload = json.dumps(payload_data, ensure_ascii=False).encode("utf-8")
        for channel_id in dict.fromkeys(channel_ids):
            send_req = Request(
                f"https://discord.com/api/v10/channels/{channel_id}/messages",
                data=payload,
                headers=headers,
                method="POST",
            )
            with urlopen(send_req, timeout=10) as response:
                response_body = response.read().decode("utf-8", errors="replace")
                discord_message = json.loads(response_body) if response_body else {}
            destination = "Big Win Log + Casino Win Log" if is_big_win else ("Casino Win Log" if is_win else "Mbot logs")
            print(f"[WEB GAME LOG] sent destination={destination} channel={channel_id} message={discord_message.get('id')} user={user_id}")
    except HTTPError as exc:
        print(f"[WEB COIN LOG HTTP ERROR] status={exc.code} body={exc.read().decode('utf-8', errors='replace')[:1000]}")
    except Exception:
        print("[WEB COIN LOG SEND ERROR]")
        traceback.print_exc()


def schedule_web_coin_log(user, game, event, change, before, after, details="", payout=None):
    """OWO専用のFlaskゲーム結果をDiscordとWeb WIN FEEDへ記録する。"""
    try:
        log_user = dict(user) if isinstance(user, dict) else {}
        # WebゲームはOWO ONLY。呼び出し元がcurrencyを渡し忘れてもMTC表記にしない。
        log_user["currency"] = "OWO"
        Thread(
            target=send_web_coin_log_sync,
            args=(log_user, str(game), str(event), int(change), int(before), int(after), str(details or ""), payout),
            daemon=True,
        ).start()
        print(f"[WEB GAME LOG] queued game={game} event={event}")
    except Exception:
        print("[WEB COIN LOG SCHEDULE ERROR]")
        traceback.print_exc()

# ==================================================
# /guess 数字・言葉当てゲーム
# ==================================================

def get_guess_lock(guild_id):
    key = str(guild_id)
    if key not in GUESS_LOCKS:
        GUESS_LOCKS[key] = asyncio.Lock()
    return GUESS_LOCKS[key]

async def set_guess_channel_locked(channel, locked):
    guild = channel.guild
    me = guild.me

    if me is None:
        raise RuntimeError("Botのサーバー情報を取得できません。")

    permissions = channel.permissions_for(me)
    if not permissions.manage_channels:
        raise PermissionError("Botに「チャンネルの管理」権限が必要です。")

    overwrite = channel.overwrites_for(guild.default_role)
    overwrite.send_messages = not locked

    await channel.set_permissions(
        guild.default_role,
        overwrite=overwrite,
        reason="数字・言葉当てゲームの開催状態変更",
    )

class GuessConfigModal(discord.ui.Modal):
    def __init__(self, view):
        super().__init__(title="数字・言葉当ての設定")
        self.parent_view = view

        if view.mode == "number":
            self.minimum_input = discord.ui.TextInput(
                label="最小値",
                placeholder="例：1",
                required=True,
                max_length=15,
            )
            self.maximum_input = discord.ui.TextInput(
                label="最大値",
                placeholder="例：100",
                required=True,
                max_length=15,
            )
            self.answer_input = discord.ui.TextInput(
                label="正解の数字",
                placeholder="範囲内の数字",
                required=True,
                max_length=15,
            )

            self.add_item(self.minimum_input)
            self.add_item(self.maximum_input)
            self.add_item(self.answer_input)
        else:
            self.answer_input = discord.ui.TextInput(
                label="正解の言葉",
                placeholder="正解となる言葉を入力",
                required=True,
                max_length=100,
            )
            self.add_item(self.answer_input)

        self.reward_input = discord.ui.TextInput(
            label="賞金（整数）",
            placeholder="例：1000",
            required=True,
            max_length=15,
        )
        self.add_item(self.reward_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not is_admin(interaction.user):
            await interaction.response.send_message(
                "サーバー管理者だけが設定できるよ。",
                ephemeral=True,
            )
            return

        if interaction.user.id != self.parent_view.owner_id:
            await interaction.response.send_message(
                "この設定パネルを開いた管理者だけが設定できるよ。",
                ephemeral=True,
            )
            return

        try:
            reward = int(str(self.reward_input.value).strip())
            if reward < 0:
                raise ValueError

            if self.parent_view.mode == "number":
                minimum = int(str(self.minimum_input.value).strip())
                maximum = int(str(self.maximum_input.value).strip())
                answer_number = int(str(self.answer_input.value).strip())

                if minimum > maximum:
                    raise ValueError

                if not minimum <= answer_number <= maximum:
                    await interaction.response.send_message(
                        "正解の数字は最小値と最大値の範囲内にしてね。",
                        ephemeral=True,
                    )
                    return

                self.parent_view.minimum = minimum
                self.parent_view.maximum = maximum
                self.parent_view.answer = str(answer_number)
            else:
                answer = str(self.answer_input.value).strip()
                if not answer:
                    raise ValueError
                self.parent_view.answer = answer

            self.parent_view.reward = reward
            self.parent_view.configured = True

        except ValueError:
            await interaction.response.send_message(
                "入力が正しくないよ。整数や数字の範囲を確認してね。",
                ephemeral=True,
            )
            return

        await interaction.response.send_message(
            "設定を保存したよ！\n"
            f"ゲーム：{'数字当て' if self.parent_view.mode == 'number' else '言葉当て'}\n"
            f"賞金：**{money(reward)}**\n"
            "設定パネルの「スタート」を押してね。",
            ephemeral=True,
        )

class GuessModeSelect(discord.ui.Select):
    def __init__(self):
        super().__init__(
            placeholder="ゲームの種類を選択",
            min_values=1,
            max_values=1,
            options=[
                discord.SelectOption(
                    label="数字当て",
                    value="number",
                    description="最小値・最大値・正解の数字を設定",
                    emoji="🔢",
                ),
                discord.SelectOption(
                    label="言葉当て",
                    value="word",
                    description="正解となる言葉を設定",
                    emoji="🔤",
                ),
            ],
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.view

        if interaction.user.id != view.owner_id or not is_admin(interaction.user):
            await interaction.response.send_message(
                "この設定を操作できるのは、パネルを開いた管理者だけだよ。",
                ephemeral=True,
            )
            return

        view.mode = self.values[0]
        view.configured = False

        await interaction.response.send_message(
            f"{'数字当て' if view.mode == 'number' else '言葉当て'}を選択したよ。\n"
            "「正解・賞金を設定」から内容を入力してね。",
            ephemeral=True,
        )

class GuessSetupView(discord.ui.View):
    def __init__(self, owner_id, channel):
        super().__init__(timeout=600)
        self.owner_id = owner_id
        self.channel = channel
        self.mode = "number"
        self.minimum = None
        self.maximum = None
        self.answer = None
        self.reward = None
        self.configured = False
        self.started = False
        self.add_item(GuessModeSelect())

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id or not is_admin(interaction.user):
            await interaction.response.send_message(
                "このパネルを操作できるのは、開いた管理者だけだよ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(
        label="正解・賞金を設定",
        style=discord.ButtonStyle.primary,
        emoji="⚙️",
    )
    async def configure_button(self, interaction, button):
        await interaction.response.send_modal(GuessConfigModal(self))

    @discord.ui.button(
        label="スタート",
        style=discord.ButtonStyle.success,
        emoji="▶️",
    )
    async def start_button(self, interaction, button):
        if self.started:
            await interaction.response.send_message(
                "この設定パネルでは、すでに開始しているよ。",
                ephemeral=True,
            )
            return

        if not self.configured or self.answer is None or self.reward is None:
            await interaction.response.send_message(
                "先にゲーム種類を選んで、正解と賞金を設定してね。",
                ephemeral=True,
            )
            return

        guild_key = str(interaction.guild.id)
        existing = guess_data.get(guild_key, {})

        if existing.get("active", False):
            await interaction.response.send_message(
                "このサーバーでは、すでにゲームを開催中だよ。",
                ephemeral=True,
            )
            return

        try:
            await set_guess_channel_locked(self.channel, False)
        except Exception as error:
            await interaction.response.send_message(
                f"チャンネルを開けなかったよ。\n"
                f"Botの権限を確認してね。\n`{error}`",
                ephemeral=True,
            )
            return

        guess_data[guild_key] = {
            "channel_id": self.channel.id,
            "host_id": self.owner_id,
            "mode": self.mode,
            "minimum": self.minimum,
            "maximum": self.maximum,
            "answer": self.answer,
            "reward": self.reward,
            "active": True,
            "finished": False,
            "started_at": datetime.now(timezone.utc).timestamp(),
        }
        save_json(GUESS_FILE, guess_data)

        self.started = True
        for item in self.children:
            item.disabled = True

        await interaction.response.edit_message(
            content=(
                "✅ **ゲームを開始したよ！**\n"
                f"回答チャンネル：{self.channel.mention}\n"
                f"ゲーム：{'数字当て' if self.mode == 'number' else '言葉当て'}\n"
                f"賞金：**{money(self.reward)}**\n"
                "回答チャンネルで答えを送信してね。"
            ),
            view=self,
        )

        await self.channel.send(
            f"🎮 **数字・言葉当てゲーム開始！**\n"
            f"賞金：**{money(self.reward)}**\n"
            + (
                f"範囲：**{self.minimum}〜{self.maximum}**"
                if self.mode == "number"
                else "正解の言葉を当ててね！"
            )
        )

async def process_guess_message(message):
    if message.guild is None:
        return

    if message.author.bot:
        return

    guild_key = str(message.guild.id)
    game = guess_data.get(guild_key)

    if not game or not game.get("active", False):
        return

    if int(game.get("channel_id", 0)) != message.channel.id:
        return

    async with get_guess_lock(message.guild.id):
        game = guess_data.get(guild_key)

        if not game or not game.get("active", False):
            return

        content = message.content.strip()
        answer = str(game.get("answer", ""))

        if game.get("mode") == "number":
            try:
                correct = int(content) == int(answer)
            except (TypeError, ValueError):
                correct = False
        else:
            correct = content.casefold() == answer.casefold()

        if not correct:
            return

        try:
            await message.add_reaction("🎉")
        except (discord.Forbidden, discord.HTTPException):
            print("[GUESS] 正解メッセージへのリアクションに失敗しました。")

        game["active"] = False
        game["finished"] = True
        game["winner_id"] = message.author.id
        game["finished_at"] = datetime.now(timezone.utc).timestamp()
        save_json(GUESS_FILE, guess_data)

        reward = max(0, int(game.get("reward", 0)))
        before = get_score(message.author.id)
        after = before + reward
        set_score(message.author.id, after)

        record_coin({
            "type": "guess_reward",
            "timestamp": datetime.now(timezone.utc).timestamp(),
            "guild_id": message.guild.id,
            "channel_id": message.channel.id,
            "user_id": message.author.id,
            "username": str(message.author),
            "mode": game.get("mode"),
            "answer": answer,
            "amount": reward,
            "before": before,
            "after": after,
        })

        try:
            await set_guess_channel_locked(message.channel, True)
        except Exception:
            print("[GUESS] 正解後のチャンネルロックに失敗しました。")
            traceback.print_exc()

        await message.channel.send(
            f"🎉 **正解！**\n"
            f"正解者：{message.author.mention}\n"
            f"賞金：**{money_change(reward)}**\n"
            f"現在の残高：**{money(after)}**"
        )

        log_embed = discord.Embed(
            title="🎉 数字・言葉当てゲーム報酬ログ",
            description=(
                f"正解者：{message.author.mention} (`{message.author.id}`)\n"
                f"回答チャンネル：{message.channel.mention}\n"
                f"ゲーム種類：{'数字当て' if game.get('mode') == 'number' else '言葉当て'}\n"
                f"正解：`{answer}`\n"
                f"賞金：**{money_change(reward)}**\n"
                f"変更前：**{money(before)}**\n"
                f"変更後：**{money(after)}**"
            ),
            color=discord.Color.green(),
        )
        await send_coin_log(message.guild, log_embed)
        await send_win_log(message.guild, message.author, "数字・言葉当てゲーム", reward, reward, details=f"正解: {answer}")

guess_group = app_commands.Group(
    name="guess",
    description="数字・言葉当てゲームを管理する",
)

@guess_group.command(
    name="setup",
    description="数字・言葉当てゲームの設定パネルを開く",
)
async def guess_setup_command(interaction: discord.Interaction):
    if interaction.guild is None or not isinstance(interaction.channel, discord.TextChannel):
        await interaction.response.send_message(
            "サーバーのテキストチャンネルで使ってね。",
            ephemeral=True,
        )
        return

    if not is_admin(interaction.user):
        await interaction.response.send_message(
            "サーバー管理者だけがゲームを設定できるよ。",
            ephemeral=True,
        )
        return

    guild_key = str(interaction.guild.id)
    current = guess_data.get(guild_key, {})

    if current.get("active", False):
        await interaction.response.send_message(
            "このサーバーでは、すでにゲームを開催中だよ。",
            ephemeral=True,
        )
        return

    channel = interaction.channel

    try:
        await set_guess_channel_locked(channel, True)
    except Exception as error:
        await interaction.response.send_message(
            f"回答チャンネルをロックできなかったよ。\n"
            f"Botの権限を確認してね。\n`{error}`",
            ephemeral=True,
        )
        return

    guess_data[guild_key] = {
        "channel_id": channel.id,
        "host_id": interaction.user.id,
        "active": False,
        "finished": False,
    }
    save_json(GUESS_FILE, guess_data)

    view = GuessSetupView(interaction.user.id, channel)

    await interaction.response.send_message(
        f"🎮 **数字・言葉当てゲーム設定**\n"
        f"回答チャンネル：{channel.mention}\n"
        "ゲーム種類を選び、「正解・賞金を設定」を押してね。\n"
        "設定後に「スタート」を押すと回答受付が始まるよ。\n\n"
        "※設定中は回答チャンネルをロックしているよ。",
        view=view,
        ephemeral=True,
    )

@guess_group.command(
    name="stop",
    description="開催中または設定中の数字・言葉当てゲームを停止する",
)
async def guess_stop_command(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message(
            "サーバー内で使ってね。",
            ephemeral=True,
        )
        return

    if not is_admin(interaction.user):
        await interaction.response.send_message(
            "サーバー管理者だけが停止できるよ。",
            ephemeral=True,
        )
        return

    game = guess_data.get(str(interaction.guild.id))

    if not game:
        await interaction.response.send_message(
            "停止できるゲーム設定がないよ。",
            ephemeral=True,
        )
        return

    channel = interaction.guild.get_channel(int(game.get("channel_id", 0)))

    game["active"] = False
    game["finished"] = True
    save_json(GUESS_FILE, guess_data)

    if channel is not None:
        try:
            await set_guess_channel_locked(channel, True)
        except Exception as error:
            await interaction.response.send_message(
                "ゲームは停止したけど、チャンネルをロックできなかったよ。\n"
                f"Botの権限を確認してね。\n`{error}`",
                ephemeral=True,
            )
            return

        try:
            await channel.send(
                f"🛑 管理者 {interaction.user.mention} がゲームを停止したよ。"
            )
        except discord.HTTPException:
            pass

    await interaction.response.send_message(
        "ゲームを停止したよ。回答チャンネルをロックしたよ。",
        ephemeral=True,
    )

bot.tree.add_command(guess_group)

# ==================================================
# .daily ログインボーナス
# ==================================================

@bot.command(name="daily")
async def daily_command(ctx):
    if ctx.author.bot:
        return

    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return

    user_id = str(ctx.author.id)
    today = datetime.now(JST).date()
    today_text = today.isoformat()

    async with DAILY_LOCK:
        user_data = daily_data.get(user_id, {})
        last_date_text = user_data.get("last_date")

        try:
            streak = int(user_data.get("streak", 0))
        except (TypeError, ValueError):
            streak = 0

        if last_date_text == today_text:
            already_received = True
            reward = 0
        else:
            already_received = False
            yesterday_text = (today - timedelta(days=1)).isoformat()
            streak = streak + 1 if last_date_text == yesterday_text else 1
            reward = DAILY_REWARD + streak * DAILY_STREAK_BONUS
            if mbot_is_vip_member(ctx.author):
                reward = (reward * 3 + 1) // 2

            current_score = get_score(ctx.author.id)
            new_score = current_score + reward
            set_score(ctx.author.id, new_score)

            daily_data[user_id] = {
                "last_date": today_text,
                "streak": streak,
                "last_reward": reward,
                "last_balance": new_score,
            }
            save_json(DAILY_FILE, daily_data)

            record_coin({
                "type": "daily",
                "timestamp": datetime.now(timezone.utc).timestamp(),
                "guild_id": ctx.guild.id,
                "user_id": ctx.author.id,
                "username": str(ctx.author),
                "amount": reward,
                "streak": streak,
                "balance": new_score,
                "date": today_text,
            })

    if already_received:
        await ctx.reply("今日はもうログインボーナスを受け取っているよ。", mention_author=False)
        return

    await ctx.reply(
        f"{streak}日目\n増やした金額：{money_change(reward)}",
        mention_author=False,
    )

    channel = await get_log_channel(ctx.guild)
    if channel is not None:
        try:
            # 埋め込み（Embed）を作成
            embed = discord.Embed(
                title="🎁 ログインボーナスログ",
                description=(
                    f"やった人：{ctx.author.mention} (`{ctx.author.id}`)\n"
                    f"増やした金額：**{money_change(reward)}**\n"
                    f"何日目か：**{streak}日目**\n"
                    f"現在の残高：**{money(new_score)}**"
                ),
                color=discord.Color.green(),
            )
            # embed引数で送信
            await channel.send(embed=embed)
        except Exception:
            print("[DAILY LOG SEND ERROR]")
            traceback.print_exc()

# ==================================================
# .jackpot ジャックポット確認コマンド
# ==================================================

@bot.command(name="jackpot", aliases=["jp", "ジャックポット"])
async def jackpot_command(ctx):
    pool = get_jackpot_pool()
    embed = discord.Embed(
        title="🎰 JACKPOT POOL 🎰",
        description=f"現在のジャックポット積立金:\n**💰 {money(pool)}**\n\n*(スロットを回すたび賭け金の10%が蓄積され、<:emoji_20:1565598463154982972> が揃うと総取りできるよ！)*",
        color=discord.Color.gold(),
    )
    await ctx.reply(embed=embed, mention_author=False)

# ==================================================
# .color 2択ゲーム
# ==================================================

class ColorBetView(discord.ui.View):
    def __init__(self, ctx, bet):
        super().__init__(timeout=60)
        self.ctx = ctx
        self.bet = bet
        self.finished = False
        self.message = None

    async def choose_color(self, interaction, chosen_color):
        if self.finished:
            await interaction.response.send_message("このゲームはもう終了しているよ。", ephemeral=True)
            return

        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("このゲームを操作できるのは賭けた本人だけだよ。", ephemeral=True)
            return

        self.finished = True
        winning_color = random.choice(["🌝", "🌚"])
        won = chosen_color == winning_color
        current_score = get_score(interaction.user.id)

        if won:
            payout = self.bet * 2
            new_score = current_score + payout
            profit = self.bet
            result_text = f"🎉 **当たり！**\n正解：{winning_color}\n配当：{money_change(payout)}"
            color = discord.Color.green()
        else:
            payout = 0
            new_score = current_score
            profit = -self.bet
            result_text = f"💸 **ハズレ！**\n正解：{winning_color}\n損失：{money_change(-self.bet)}"
            color = discord.Color.red()

        set_score(interaction.user.id, new_score)

        house_result = transfer_to_house(
            interaction.user.id,
            profit,
            interaction.guild.id if interaction.guild else None,
            "color",
        )

        for item in self.children:
            item.disabled = True

        house_text = ""
        if house_result is not None:
            house_text = (
                f"\n胴元の残高変動：{money_change(house_result['change'])}"
                f"\n胴元の残高：{money(house_result['after'])}"
            )

        embed = discord.Embed(
            title="🌝🌚 2択ゲーム",
            description=(
                f"プレイヤー：{interaction.user.mention}\n"
                f"選んだ色：{chosen_color}\n\n{result_text}\n\n"
                f"賭け金：{money(self.bet)}\n収支：{money_change(profit)}\n"
                f"残高：{money(new_score)}{house_text}"
            ),
            color=color,
        )

        await interaction.response.edit_message(embed=embed, view=self)

        if won:
            await send_win_log(interaction.guild, interaction.user, "2択ゲーム", profit, payout, self.bet, f"選択: {chosen_color} / 正解: {winning_color}")

        record_coin({
            "type": "color",
            "timestamp": datetime.now(timezone.utc).timestamp(),
            "guild_id": interaction.guild.id if interaction.guild else None,
            "user_id": interaction.user.id,
            "username": str(interaction.user),
            "bet": self.bet,
            "chosen_color": chosen_color,
            "winning_color": winning_color,
            "won": won,
            "payout": payout,
            "amount": profit,
            "profit": profit,
            "balance": new_score,
        })

        if interaction.guild is not None:
            description = (
                f"ユーザー：{interaction.user.mention} (`{interaction.user.id}`)\n"
                f"選択：{chosen_color}\n正解：{winning_color}\n"
                f"結果：{'当たり' if won else 'ハズレ'}\n"
                f"賭け金：**{money(self.bet)}**\n配当：**{money(payout)}**\n"
                f"収支：**{money_change(profit)}**\n残高：**{money(new_score)}**"
            )

            if house_result is not None:                description += (
                    f"\n胴元の変動：**{money_change(house_result['change'])}**"                    f"\n胴元の残高：**{money(house_result['after'])}**"
                )

            await send_coin_log(
                interaction.guild,
                discord.Embed(
                    title="🌝🌚 2択ゲームログ",
                    description=description,
                    color=color,
                ),
            )

    @discord.ui.button(label="表", emoji="🌝", style=discord.ButtonStyle.danger)
    async def red_button(self, interaction, button):
        await self.choose_color(interaction, "🌝")

    @discord.ui.button(label="裏", emoji="🌚", style=discord.ButtonStyle.primary)
    async def blue_button(self, interaction, button):
        await self.choose_color(interaction, "🌚")

    async def on_timeout(self):
        if self.finished:
            return

        self.finished = True
        current_score = get_score(self.ctx.author.id)
        refunded_score = current_score + self.bet
        set_score(self.ctx.author.id, refunded_score)

        for item in self.children:
            item.disabled = True

        embed = discord.Embed(
            title="🌝🌚 2択ゲーム",
            description=(
                f"プレイヤー：{self.ctx.author.mention}\n\n"
                "時間切れ！今回はゲームをキャンセルしたよ。\n"
                f"賭け金 **{money(self.bet)}** を返したよ。\n"
                f"残高：**{money(refunded_score)}**"
            ),
            color=discord.Color.gold(),
        )

        if self.message is not None:
            try:
                await self.message.edit(embed=embed, view=self)
            except (discord.NotFound, discord.HTTPException):
                pass

        record_coin({
            "type": "color_refund",
            "timestamp": datetime.now(timezone.utc).timestamp(),
            "guild_id": self.ctx.guild.id if self.ctx.guild else None,
            "user_id": self.ctx.author.id,
            "username": str(self.ctx.author),
            "bet": self.bet,
            "amount": self.bet,
            "balance": refunded_score,
        })

        if self.ctx.guild is not None:
            await send_coin_log(
                self.ctx.guild,
                discord.Embed(
                    title="🌝🌚 2択ゲーム返金ログ",
                    description=(
                        f"ユーザー：{self.ctx.author.mention} (`{self.ctx.author.id}`)\n"
                        "理由：選択時間切れ\n"
                        f"返金額：**{money(self.bet)}**\n"
                        f"残高：**{money(refunded_score)}**"
                    ),
                    color=discord.Color.gold(),
                ),
            )

@bot.command(name="color", aliases=["色当て", "redblue", "cl"])
async def color_command(ctx, bet_text: str):
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return

    bet = resolve_bet(ctx.author.id, bet_text)
    if bet is None:
        await ctx.reply("賭け金は数字か `all` で指定してね。\n例：`.color 500` / `.color all`", mention_author=False)
        return

    if bet <= 0:
        await ctx.reply("賭け金に使える残高がないよ。", mention_author=False)
        return

    settings = get_server_settings(ctx.guild.id)
    bet_limits = settings.get("bet_limits", {})
    color_limit = bet_limits.get("color", {"min": 0, "max": "inf"})
    
    min_bet = color_limit.get("min", 0)
    max_bet = color_limit.get("max", "inf")

    if bet < min_bet:
        max_str = "無制限" if max_bet == "inf" else money(max_bet)
        await ctx.reply(f"カラーの最低賭け金は **{money(min_bet)}** だよ。", mention_author=False)
        return

    if max_bet != "inf" and bet > max_bet:
        await ctx.reply(f"カラーの最高賭け金は **{money(max_bet)}** までだよ。", mention_author=False)
        return

    current_score = get_score(ctx.author.id)
    if bet > current_score:
        await ctx.reply(f"残高が足りないよ！\n残高：{money(current_score)}", mention_author=False)
        return

    set_score(ctx.author.id, current_score - bet)

    embed = discord.Embed(
        title="🌝🌚 2択ゲーム",
        description=(
            f"プレイヤー：{ctx.author.mention}\n賭け金：**{money(bet)}**\n\n"
            "🌝 表か 🌚 裏を選んでね！\n"
            "当たりなら賭け金込みで2倍が戻るよ。\n"
            "ハズレなら賭け金を失うよ。\n\n"
            "60秒以内に選んでね。時間切れは返金されるよ。"
        ),
        color=discord.Color.blurple(),
    )

    view = ColorBetView(ctx, bet)

    try:
        message = await ctx.reply(embed=embed, view=view, mention_author=False)
        view.message = message
    except Exception:
        current_score = get_score(ctx.author.id)
        set_score(ctx.author.id, current_score + bet)
        raise

# ==================================================
# .dice 4個のサイコロゲーム（賭け金なし）
# ==================================================

DICE_COLORS = {
    "a": {"name": "赤", "emoji": "🔴", "custom": "aka"},
    "b": {"name": "青", "emoji": "🔵", "custom": "ao"},
    "y": {"name": "黄色", "emoji": "🟡", "custom": "kiro"},
    "o": {"name": "オレンジ", "emoji": "🟠", "custom": "orengi"},
    "g": {"name": "緑", "emoji": "🟢", "custom": "midori"},
    "p": {"name": "紫", "emoji": "🟣", "custom": "murasaki"},
}

DICE_ROLLING_EMOJI = "<a:emoji_31:1572239943718150164>"

def get_dice_emoji(guild, color_key):
    color = DICE_COLORS[color_key]
    if guild is not None:
        for emoji in guild.emojis:
            if emoji.name == color["custom"]:
                return str(emoji)
    return color["emoji"]


class DiceColorSelect(discord.ui.Select):
    def __init__(self, game_view):
        self.game_view = game_view
        options = [
            discord.SelectOption(
                label=data["name"],
                value=key,
                emoji=data["emoji"],
            )
            for key, data in DICE_COLORS.items()
        ]
        super().__init__(
            placeholder="次に狙う色を選んでね",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction):
        view = self.game_view
        if interaction.user.id != view.player_id:
            await interaction.response.send_message(
                "このゲームを操作できるのは開始した本人だけだよ。",
                ephemeral=True,
            )
            return
        if view.finished:
            await interaction.response.send_message(
                "このゲームはもう終了しているよ。",
                ephemeral=True,
            )
            return
        await view.roll_again(interaction, self.values[0])


class DiceGameView(discord.ui.View):
    def __init__(self, ctx):
        super().__init__(timeout=180)
        self.ctx = ctx
        self.player_id = ctx.author.id
        self.guild = ctx.guild
        self.finished = False
        self.message = None
        self.round_number = 0

    def roll_dice(self):
        return [random.choice(list(DICE_COLORS.keys())) for _ in range(4)]

    def format_dice(self, dice):
        return " ".join(get_dice_emoji(self.guild, color) for color in dice)

    def make_rolling_embed(self, chosen_color):
        return discord.Embed(
            description=" ".join([DICE_ROLLING_EMOJI] * 4),
            color=discord.Color.blurple(),
        )

    def make_result_embed(self, dice, chosen_color, count):
        if count in (1, 4):
            color = discord.Color.green()
        elif count in (2, 3):
            color = discord.Color.blurple()
        else:
            color = discord.Color.red()

        return discord.Embed(
            description=self.format_dice(dice),
            color=color,
        )

    async def show_roll(self, chosen_color, interaction=None):
        self.round_number += 1
        self.clear_items()
        rolling_embed = self.make_rolling_embed(chosen_color)

        if interaction is not None:
            await interaction.response.edit_message(
                content=None,
                embed=rolling_embed,
                view=None,
            )
        else:
            await self.message.edit(
                content=None,
                embed=rolling_embed,
                view=None,
            )

        await asyncio.sleep(1)

        dice = self.roll_dice()
        count = dice.count(chosen_color)
        result_embed = self.make_result_embed(dice, chosen_color, count)

        if count in (2, 3):
            self.add_item(DiceColorSelect(self))

        await self.message.edit(
            content=None,
            embed=result_embed,
            view=self if count in (2, 3) else None,
        )

        if count in (0, 1, 4):
            self.finished = True
            self.stop()

    async def roll_again(self, interaction, chosen_color):
        await self.show_roll(chosen_color, interaction=interaction)

    async def on_timeout(self):
        if self.finished or self.message is None:
            return
        self.finished = True
        self.stop()
        for item in self.children:
            item.disabled = True
        try:
            await self.message.edit(
                content=None,
                embed=discord.Embed(
                    title="⏰ 時間切れ",
                    description="ゲームを終了したよ。",
                    color=discord.Color.orange(),
                ),
                view=self,
            )
        except (discord.NotFound, discord.HTTPException):
            pass


@bot.command(name="dice", aliases=["mdice", "ダイス", "サイコロ"])
async def dice_command(ctx, color_text: str = None):
    if ctx.guild is None:
        await ctx.reply(
            "このコマンドはサーバー内で使ってね。",
            mention_author=False,
        )
        return

    color_key = (color_text or "").strip().lower()
    if color_key not in DICE_COLORS:
        await ctx.reply(
            "色を選んでね！\n"
            "`a` 赤 / `b` 青 / `y` 黄色 / "
            "`o` オレンジ / `g` 緑 / `p` 紫\n"
            "例：`.dice a`",
            mention_author=False,
        )
        return

    view = DiceGameView(ctx)
    view.round_number = 1
    message = await ctx.reply(
        embed=view.make_rolling_embed(color_key),
        mention_author=False,
    )
    view.round_number = 0
    view.message = message
    await view.show_roll(color_key)

# ==================================================
# .mine 爆弾ゲーム
# ==================================================

active_mine_users = set()


async def send_mine_log(guild, embed):
    # MINESのログは、ゲームを遊んだサーバーに関係なく
    # LOG_CHANNEL_IDで指定したメインサーバーのチャンネルへ送信する。
    try:
        if guild is not None:
            embed.add_field(
                name="プレイしたサーバー",
                value=f"{guild.name} (ID: {guild.id})",
                inline=False,
            )

        channel = bot.get_channel(LOG_CHANNEL_ID)
        if channel is None:
            channel = await bot.fetch_channel(LOG_CHANNEL_ID)

        if not isinstance(channel, discord.TextChannel):
            print("[MINE LOG ERROR] 固定ログ送信先がテキストチャンネルではありません。")
            return

        me = channel.guild.me
        if me is None:
            print("[MINE LOG ERROR] メインサーバーのBotメンバー情報を取得できません。")
            return

        permissions = channel.permissions_for(me)
        if not permissions.view_channel or not permissions.send_messages:
            print("[MINE LOG ERROR] メインサーバーのログチャンネルへの閲覧・送信権限がありません。")
            return

        await channel.send(embed=embed)
        print(f"[MINE LOG] メインサーバーへ送信成功: channel={channel.id}")
    except discord.NotFound:
        print(f"[MINE LOG ERROR] メインサーバーのログチャンネルが見つかりません: {LOG_CHANNEL_ID}")
    except discord.Forbidden:
        print("[MINE LOG ERROR] メインサーバーのログチャンネルへのアクセスが拒否されました。")
    except discord.HTTPException:
        print("[MINE LOG ERROR] ログ送信中にDiscord APIエラーが発生しました。")
        traceback.print_exc()
    except Exception:
        print("[MINE LOG ERROR] ログ送信中に予期しないエラーが発生しました。")
        traceback.print_exc()


class MineGameView(discord.ui.LayoutView):
    def __init__(self, ctx, bet, size, bomb_count):
        super().__init__(timeout=300)
        self.ctx = ctx
        self.player_id = ctx.author.id
        self.guild = ctx.guild
        self.bet = bet
        self.size = size
        self.total_cells = size * size
        self.bomb_count = bomb_count
        self.safe_total = self.total_cells - bomb_count
        self.bombs = set(random.sample(range(self.total_cells), bomb_count))
        self.opened_safe = set()
        self.cell_symbols = {}
        self.multiplier_adjustment = 0.0
        game_settings = get_server_settings(ctx.guild.id if ctx.guild else None)
        self.base_multiplier_rate = float(game_settings.get("mine_base_multiplier", 0.85))
        self.finished = False
        self.message = None
        self.multiplier = 1.0
        self.inline_cashout_button = None
        self.cell_buttons = {}
        self.cell_select = None

        for index in range(self.total_cells):
            button = ui.Button(
                label="？",
                style=discord.ButtonStyle.secondary,
                custom_id=f"mine:{self.player_id}:{index}",
            )

            async def cell_callback(interaction, cell_index=index):
                await self.open_cell(interaction, cell_index)

            button.callback = cell_callback
            self.cell_buttons[index] = button

        if size != 5:
            cashout_button = ui.Button(
                label="Cash Out",
                emoji="💵",
                style=discord.ButtonStyle.success,
                disabled=True,
                custom_id=f"minecashout_inline:{self.player_id}",
            )
            cashout_button.callback = self.inline_cashout_callback
            self.inline_cashout_button = cashout_button

        self.rebuild_container()

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.player_id:
            await interaction.response.send_message(
                "このゲームを操作できるのは賭けた本人だけだよ。",
                ephemeral=True,
            )
            return False
        if self.finished:
            await interaction.response.send_message(
                "このゲームはもう終了しているよ。",
                ephemeral=True,
            )
            return False
        return True

    async def inline_cashout_callback(self, interaction):
        await self.cashout(interaction)

    def base_multiplier(self, opened):
        if opened <= 0:
            return 1.0
        denominator = math.comb(self.total_cells, opened)
        numerator = math.comb(self.safe_total, opened)
        return round(self.base_multiplier_rate * denominator / numerator, 2)

    def current_multiplier(self):
        opened = len(self.opened_safe)
        return max(0.01, round(self.base_multiplier(opened) + self.multiplier_adjustment, 2))

    def next_multiplier(self):
        opened = len(self.opened_safe) + 1
        if opened > self.safe_total:
            return self.multiplier
        return max(0.01, round(self.base_multiplier(opened) + self.multiplier_adjustment, 2))

    def rebuild_container(self, status="playing", result_text=None):
        self.clear_items()

        opened_count = len(self.opened_safe)
        safe_symbols = (
            f"💵 **{sum(1 for v in self.cell_symbols.values() if v == '💵')}**　"
            f"💍 **{sum(1 for v in self.cell_symbols.values() if v == '💍')}**　"
            f"💎 **{sum(1 for v in self.cell_symbols.values() if v == '💎')}**"
        )

        if status == "playing":
            current_payout = int(self.bet * self.multiplier) if opened_count else 0
            next_multiplier = self.next_multiplier()
            display_text = (
                f"## 💣 MINES\n"
                f"{self.ctx.author.mention} マスを選んでね！\n"
                "爆弾を引く前に「Cash Out」でいつでも終了できるよ。\n\n"
                f"💵 **賭け金**：{money(self.bet)}\n"
                f"🧩 **盤面**：{self.size}×{self.size}\n"
                f"💣 **爆弾**：{self.bomb_count}個\n"
                f"📈 **現在の倍率**：{self.multiplier:.2f}倍\n"
                f"💰 **現在の精算額**：{money(current_payout)}\n"
                f"➡️ **次のマス**：{next_multiplier:.2f}倍 / {money(int(self.bet * next_multiplier))}\n"
                f"🎲 **出目**：{safe_symbols}\n"
                f"開いた安全マス：**{opened_count}/{self.safe_total}**"
            )
        else:
            payout = int(self.bet * self.multiplier) if status == "win" else (self.bet if status == "timeout" else 0)
            profit = payout - self.bet
            title = "🎉 MINES — CLEAR!" if status == "win" else "💥 MINES — BOOM!" if status == "lose" else "⏰ MINES — TIME UP"
            display_text = (
                f"## {title}\n"
                f"{result_text or 'ゲーム終了！'}\n\n"
                f"👤 {self.ctx.author.mention}\n"
                f"💵 **賭け金**：{money(self.bet)}　💰 **払戻し**：{money(payout)}\n"
                f"📊 **収支**：{money_change(profit)}　📈 **最終倍率**：{self.multiplier:.2f}倍\n"
                f"🧩 **盤面**：{self.size}×{self.size} / 💣 **爆弾**：{self.bomb_count}個\n"
                f"💎 **安全マス**：{opened_count}/{self.safe_total}\n"
                f"🎲 **出目内訳**：{safe_symbols}\n"
                f"🏦 **終了後残高**：{money(get_score(self.player_id))}"
            )

        components = [ui.TextDisplay(display_text)]
        for row_start in range(0, self.total_cells, self.size):
            row_buttons = [
                self.cell_buttons[index]
                for index in range(row_start, min(row_start + self.size, self.total_cells))
            ]
            components.append(ui.ActionRow(*row_buttons))

        if self.inline_cashout_button:
            components.append(ui.ActionRow(self.inline_cashout_button))

        self.add_item(ui.Container(*components))

    def reveal_board(self, exploded_index=None):
        for index, item in self.cell_buttons.items():
            item.disabled = True
            if index == exploded_index:
                item.label = "💥"
                item.style = discord.ButtonStyle.danger
            elif index in self.bombs:
                item.label = "💣"
                item.style = discord.ButtonStyle.danger
            elif index in self.opened_safe:
                item.label = self.cell_symbols.get(index, "💵")
                item.style = discord.ButtonStyle.success
            else:
                item.label = "・"
                item.style = discord.ButtonStyle.secondary

        if self.cell_select:
            options = []
            for option in self.cell_select.options:
                index = int(option.value)
                row_col = f"{index // self.size + 1}行{index % self.size + 1}列"
                if index == exploded_index:
                    label, emoji = f"💥 {row_col}", "💥"
                elif index in self.bombs:
                    label, emoji = f"💣 {row_col}", "💣"
                elif index in self.opened_safe:
                    symbol = self.cell_symbols.get(index, "💵")
                    label, emoji = f"{symbol} {row_col}", symbol
                else:
                    label, emoji = f"・ {row_col}", "▫️"
                options.append(discord.SelectOption(label=label, value=str(index), emoji=emoji))
            self.cell_select.options = options
            self.cell_select.disabled = True
            self.cell_select.placeholder = "ゲーム終了"
    async def open_cell(self, interaction, index):
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("このゲームを操作できるのは賭けた本人だけだよ。", ephemeral=True)
            return
        if self.finished:
            await interaction.response.send_message("このゲームはもう終了しているよ。", ephemeral=True)
            return
        if index in self.opened_safe:
            await interaction.response.send_message("そのマスはもう開いているよ。", ephemeral=True)
            return

        if index in self.bombs:
            await interaction.response.defer()
            await self.finish_game(
                "lose",
                "💥 爆弾を引いたため賭け金を失ったよ。",
                exploded_index=index,
            )
            return

        # 安全マスを開いたときの出目。💵=変化なし、💍=±0.05倍、💎=+0.1倍
        symbol = random.choice(["💵", "💍", "💎"])
        adjustment = 0.0
        if symbol == "💍":
            adjustment = random.choice([-0.05, 0.05])
        elif symbol == "💎":
            adjustment = 0.1

        self.opened_safe.add(index)
        self.cell_symbols[index] = symbol
        self.multiplier_adjustment = round(self.multiplier_adjustment + adjustment, 2)
        self.multiplier = self.current_multiplier()

        if index in self.cell_buttons:
            button = self.cell_buttons[index]
            button.label = symbol
            button.style = discord.ButtonStyle.success
            button.disabled = True
        if self.cell_select:
            options = []
            for option in self.cell_select.options:
                cell_index = int(option.value)
                if cell_index == index:
                    opened_symbol = self.cell_symbols.get(cell_index, "💵")
                    options.append(discord.SelectOption(
                        label=f"{opened_symbol} {cell_index // self.size + 1}行{cell_index % self.size + 1}列",
                        value=str(cell_index),
                        emoji=opened_symbol,
                    ))
                else:
                    options.append(option)
            self.cell_select.options = options

        if self.inline_cashout_button:
            self.inline_cashout_button.disabled = False
        if len(self.opened_safe) >= self.safe_total:
            await interaction.response.defer()
            await self.finish_game("win", "🏆 すべての安全マスを開いたよ！")
            return

        payout = int(self.bet * self.multiplier)
        self.rebuild_container()
        await interaction.response.edit_message(view=self)

    async def cashout(self, interaction):
        if interaction.user.id != self.player_id:
            await interaction.response.send_message("このゲームを操作できるのは賭けた本人だけだよ。", ephemeral=True)
            return
        if self.finished:
            await interaction.response.send_message("このゲームはもう終了しているよ。", ephemeral=True)
            return
        if not self.opened_safe:
            await interaction.response.send_message("まず安全マスを1つ以上開いてね。", ephemeral=True)
            return
        await interaction.response.defer()
        await self.finish_game("win", "💰 好きなタイミングで精算したよ！")

    async def finish_game(self, result, result_text, exploded_index=None):
        if self.finished:
            return
        self.finished = True
        active_mine_users.discard(self.player_id)

        current_score = get_score(self.player_id)
        if result == "win":
            payout = int(self.bet * self.multiplier)
            new_score = current_score + payout
            profit = payout - self.bet
        elif result == "timeout":
            payout = self.bet
            new_score = current_score + self.bet
            profit = 0
        else:
            payout = 0
            new_score = current_score
            profit = -self.bet

        set_score(self.player_id, new_score)
        house_result = transfer_to_house(
            self.player_id,
            profit,
            self.guild.id if self.guild else None,
            "mine",
        )

        self.reveal_board(exploded_index=exploded_index)
        if self.inline_cashout_button:
            self.inline_cashout_button.disabled = True
        self.rebuild_container(result, result_text)
        try:
            if self.message:
                await self.message.edit(view=self)
        except (discord.NotFound, discord.HTTPException):
            pass

        log_embed = discord.Embed(
            title=f"💣 MINES ゲームログ — {result.upper()}",
            description=f"プレイヤー：{self.ctx.author.mention}",
            color=discord.Color.green() if result == "win" else discord.Color.orange() if result == "timeout" else discord.Color.red(),
            timestamp=datetime.now(timezone.utc),
        )
        log_embed.add_field(name="プレイしたサーバー", value=f"{self.guild.name} (ID: {self.guild.id})" if self.guild else "不明", inline=False)
        log_embed.add_field(name="ユーザー名", value=str(self.ctx.author), inline=True)
        log_embed.add_field(name="ユーザーID", value=str(self.player_id), inline=True)
        log_embed.add_field(name="賭け金", value=money(self.bet), inline=True)
        log_embed.add_field(name="盤面", value=f"{self.size}×{self.size}", inline=True)
        log_embed.add_field(name="爆弾の数", value=f"{self.bomb_count}個", inline=True)
        log_embed.add_field(name="開いた安全マス", value=f"{len(self.opened_safe)} / {self.safe_total}", inline=True)
        log_embed.add_field(name="最終倍率", value=f"{self.multiplier:.2f}倍", inline=True)
        log_embed.add_field(
            name="出目内訳",
            value=(
                f"💵 {sum(1 for v in self.cell_symbols.values() if v == '💵')}個 / "
                f"💍 {sum(1 for v in self.cell_symbols.values() if v == '💍')}個 / "
                f"💎 {sum(1 for v in self.cell_symbols.values() if v == '💎')}個"
            ),
            inline=True,
        )
        log_embed.add_field(name="払い戻し", value=money(payout), inline=True)
        log_embed.add_field(name="利益 / 損失", value=money_change(profit), inline=True)
        log_embed.add_field(name="終了後の残高", value=money(new_score), inline=False)
        if house_result is not None:
            log_embed.add_field(name="胴元の残高変動", value=money_change(house_result["change"]), inline=True)
        await send_mine_log(self.guild, log_embed)
        if result == "win" and profit > 0:
            await send_win_log(self.guild, self.ctx.author, "MINES", profit, payout, self.bet, f"最終倍率: {self.multiplier:.2f}倍")

    async def on_timeout(self):
        if not self.finished:
            await self.finish_game("timeout", "時間切れになったため賭け金を返金したよ。")


@bot.command(name="mine", aliases=["マイン", "m"])
async def mine_command(ctx, bet_text: str, size: int, bomb_count: int):
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return
    if ctx.author.id in active_mine_users:
        await ctx.reply("すでにマインズをプレイ中だよ！先に今のゲームを終わらせてね。", mention_author=False)
        return
    mine_settings = get_server_settings(ctx.guild.id)
    allowed_sizes = mine_settings.get("mine_sizes", [3, 4])
    if size not in allowed_sizes:
        allowed_text = " / ".join(f"{value}×{value}" for value in allowed_sizes)
        await ctx.reply(f"現在起動できる盤面は **{allowed_text}** だよ。", mention_author=False)
        return

    total_cells = size * size
    if not 1 <= bomb_count <= total_cells - 1:
        await ctx.reply(f"爆弾の数は1〜{total_cells - 1}個で指定してね。", mention_author=False)
        return

    current_score = get_score(ctx.author.id)
    # MINESの最大賭け金は250,000。all指定でも上限を超えない。
    if str(bet_text).strip().casefold() == "all":
        bet = min(current_score, 250000)
    else:
        bet = resolve_bet(ctx.author.id, bet_text)

    if bet is None or bet <= 0:
        await ctx.reply("賭け金は1以上の数字か all で指定してね。", mention_author=False)
        return
    if bet > 250000:
        await ctx.reply("MINESの最大賭け金は **250,000** だよ。", mention_author=False)
        return

    if bet > current_score:
        await ctx.reply(f"残高が足りないよ！\n残高：**{money(current_score)}**", mention_author=False)
        return

    set_score(ctx.author.id, current_score - bet)
    active_mine_users.add(ctx.author.id)
    view = MineGameView(ctx, bet, size, bomb_count)
    try:
        message = await ctx.reply(view=view, mention_author=False)
        view.message = message
    except Exception:
        view.finished = True
        active_mine_users.discard(ctx.author.id)
        set_score(ctx.author.id, get_score(ctx.author.id) + bet)
        if view.message:
            for item in view.children:
                if isinstance(item, discord.ui.Button):
                    item.disabled = True
            try:
                await view.message.edit(content="ゲームの開始に失敗したため賭け金を返金したよ。", embed=None, view=view)
            except discord.HTTPException:
                pass
        raise


# ==================================================
# .cash 残高確認
# ==================================================

@bot.command(name="cash", aliases=["balance", "bal", "残高"])
async def cash_command(ctx, member: discord.Member = None):
    # 同じDiscordメッセージが複数のBotプロセスに届いても、返信は1回だけにする。
    # Tursoの一意制約で原子的に処理し、プロセス間でも重複を防止する。
    try:
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS bot_command_dedupe (
                        message_id BIGINT PRIMARY KEY,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    INSERT INTO bot_command_dedupe (message_id)
                    VALUES (?)
                    ON CONFLICT (message_id) DO NOTHING
                    RETURNING message_id
                """, (int(ctx.message.id),))
                if not cursor.fetchone():
                    return
                member = member or ctx.author
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id = ?",
                    (str(member.id),),
                )
                row = cursor.fetchone()
                amount = int(row[0] or 0) if row else 0
    except Exception:
        # DB重複防止が使えない場合は既存の残高表示を止めず、エラーを記録する。
        print("[CASH DEDUPE ERROR] Turso dedupe claim failed")
        traceback.print_exc()

    # 残高は上の同一DB接続で取得済み。
    scores[str(member.id)] = amount

    embed = discord.Embed(
        title="💰 残高",
        description=f"{member.mention} の残高：**{money(amount)}**",
        color=discord.Color.gold(),
    )
    await ctx.reply(embed=embed, mention_author=False)

# ==================================================
# /all_cash 全メンバーの残高一覧
# ==================================================

SCORE_LIST_PER_PAGE = 15

class AllCashView(discord.ui.View):
    def __init__(self, pages, author_id):
        super().__init__(timeout=180)
        self.pages = pages
        self.page_index = 0
        self.author_id = author_id
        self.update_buttons()

    def update_buttons(self):
        self.previous_button.disabled = self.page_index <= 0
        self.next_button.disabled = self.page_index >= len(self.pages) - 1

    def make_embed(self):
        embed = discord.Embed(
            title="💰 全メンバーの残高一覧",
            description=self.pages[self.page_index],
            color=discord.Color.gold(),
        )
        embed.set_footer(text=f"{self.page_index + 1} / {len(self.pages)} ページ")
        return embed

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message(
                "この一覧を操作できるのは実行した本人だけだよ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="前へ", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction, button):
        self.page_index -= 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="次へ", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction, button):
        self.page_index += 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)


# VIP+コマンド定義は下の1か所に集約




# /code use show — Web報酬コードの利用履歴（Botオーナー専用）
code_group = app_commands.Group(name="code", description="報酬コード管理")
code_use_group = app_commands.Group(name="use", description="コード利用履歴", parent=code_group)


class CodeUseHistoryView(discord.ui.View):
    def __init__(self, rows, author_id, page=0):
        super().__init__(timeout=180)
        self.rows = rows
        self.author_id = int(author_id)
        self.page = page
        self.page_size = 10
        self.update_buttons()

    def update_buttons(self):
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = (self.page + 1) * self.page_size >= len(self.rows)

    def make_embed(self):
        start = self.page * self.page_size
        page_rows = self.rows[start:start + self.page_size]
        embed = discord.Embed(
            title="🎟️ 報酬コード利用履歴",
            description="誰がどのコードを使用したかの記録だよ。",
            color=discord.Color.gold(),
        )
        if not page_rows:
            embed.description = "まだコードの利用履歴はないよ。"
        for code, user_id, currency, reward, used_at in page_rows:
            timestamp = int(used_at.timestamp()) if used_at else 0
            embed.add_field(
                name=f"{str(code)} — {int(reward):,} {currency}",
                value=f"ユーザー：<@{user_id}> (`{user_id}`)\n使用日時：<t:{timestamp}:F>" if timestamp else f"ユーザー：<@{user_id}> (`{user_id}`)",
                inline=False,
            )
        total_pages = max(1, (len(self.rows) + self.page_size - 1) // self.page_size)
        embed.set_footer(text=f"{self.page + 1} / {total_pages} ページ • 全 {len(self.rows)} 件")
        return embed

    async def interaction_check(self, interaction):
        if interaction.user.id != self.author_id:
            await interaction.response.send_message("この履歴を操作できるのは実行した本人だけだよ。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="前へ", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction, button):
        self.page -= 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="次へ", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction, button):
        self.page += 1
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)


@code_use_group.command(name="show", description="誰がどの報酬コードを使ったか表示（オーナー専用）")
async def code_use_show_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_reward_codes (
                        code TEXT PRIMARY KEY, currency TEXT NOT NULL CHECK (currency IN ('OWO','MTC')),
                        reward BIGINT NOT NULL CHECK (reward > 0), conditions TEXT NOT NULL DEFAULT '{}',
                        max_uses BIGINT, used_count BIGINT NOT NULL DEFAULT 0, active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_reward_code_uses (
                        code TEXT NOT NULL REFERENCES web_reward_codes(code), user_id TEXT NOT NULL,
                        currency TEXT NOT NULL, reward BIGINT NOT NULL, used_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (code,user_id)
                    )
                """)
                cursor.execute("""
                    SELECT code,user_id,currency,reward,used_at
                    FROM web_reward_code_uses
                    ORDER BY used_at DESC
                    LIMIT 500
                """)
                rows = cursor.fetchall()
        view = CodeUseHistoryView(rows, interaction.user.id)
        await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)
    except Exception:
        traceback.print_exc()
        await interaction.followup.send("コード利用履歴の取得に失敗したよ。Tursoの接続を確認してね。", ephemeral=True)


bot.tree.add_command(code_group)


# /vip plus setting — VIP+配当ボーナス・キャッシュバック設定（Botオーナー専用）
vip_group = app_commands.Group(name="vip", description="VIP特典設定")
vip_plus_group = app_commands.Group(name="plus", description="VIP+特典設定", parent=vip_group)


@vip_plus_group.command(name="setting", description="VIP+の配当ボーナスとキャッシュバック率を設定")
@app_commands.describe(
    payout_bonus_percent="勝利時の純利益に追加する配当ボーナス（0〜1000%）",
    cashback_percent="負けた場合にBET額から戻す割合（0〜100%）",
)
async def vip_plus_setting_command(
    interaction: discord.Interaction,
    payout_bonus_percent: app_commands.Range[int, 0, 1000],
    cashback_percent: app_commands.Range[int, 0, 100],
):
    if not await require_owner(interaction):
        return
    settings = get_vip_plus_settings()
    settings.update({
        "role_id": MBOT_VIP_PLUS_ROLE_ID,
        "payout_bonus_percent": int(payout_bonus_percent),
        "cashback_percent": int(cashback_percent),
    })
    try:
        save_json(VIP_PLUS_SETTINGS_KEY, settings)
    except Exception:
        await interaction.response.send_message("❌ VIP+設定をTursoに保存できなかったよ。", ephemeral=True)
        return
    await interaction.response.send_message(
        "✅ **VIP+設定を保存したよ！**\\n"
        f"対象ロール：<@&{MBOT_VIP_PLUS_ROLE_ID}>\\n"
        f"配当ボーナス：+{int(payout_bonus_percent)}%\\n"
        f"負け時キャッシュバック：{int(cashback_percent)}%",
        ephemeral=True,
    )


bot.tree.add_command(vip_group)


@bot.tree.command(name="code_setup", description="Web版Moreで使える報酬コードを作成（オーナー専用）")
@app_commands.describe(
    code="引き換えコード（英数字・最大32文字）",
    currency="報酬通貨",
    reward="付与するゲーム内スコア",
    conditions="条件をカンマ区切りで指定：deposit,limit（複数可／空欄なら無条件）",
    min_owo_deposit="必要な累計OWO入金スコア（deposit条件用）",
    max_uses="コード全体の利用上限人数（limit条件用）",
)
@app_commands.choices(currency=[
    app_commands.Choice(name="OWO", value="OWO"),
    app_commands.Choice(name="MTC", value="MTC"),
])
async def code_setup_command(
    interaction: discord.Interaction,
    code: str,
    currency: app_commands.Choice[str],
    reward: app_commands.Range[int, 1, 2000000000],
    conditions: str = "",
    min_owo_deposit: app_commands.Range[int, 1, 2000000000] = 1,
    max_uses: app_commands.Range[int, 1, 1000000] = 1,
):
    if not await require_owner(interaction):
        return
    code_value = str(code).upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code_value):
        await interaction.response.send_message("コードは英大文字・数字・_・-の3〜32文字で入力してね。", ephemeral=True)
        return
    selected = {part.strip().lower() for part in str(conditions or "").split(",") if part.strip()}
    if not selected.issubset({"deposit", "limit"}):
        await interaction.response.send_message("conditionsは deposit と limit だけ指定できるよ。例：deposit,limit", ephemeral=True)
        return
    min_deposit = int(min_owo_deposit) if "deposit" in selected else None
    max_count = int(max_uses) if "limit" in selected else None
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_reward_codes (
                        code TEXT PRIMARY KEY, currency TEXT NOT NULL CHECK (currency IN ('OWO','MTC')),
                        reward BIGINT NOT NULL CHECK (reward > 0), conditions TEXT NOT NULL DEFAULT '{}',
                        max_uses BIGINT, used_count BIGINT NOT NULL DEFAULT 0, active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    INSERT INTO web_reward_codes(code,currency,reward,conditions,max_uses,created_by)
                    VALUES (?,?,?,?,?,?)
                """, (code_value,currency.value,int(reward),json.dumps({"min_owo_deposit":min_deposit}),max_count,str(interaction.user.id)))
        await interaction.response.send_message(
            f"✅ コード **{code_value}** を作成したよ。\n報酬：**{int(reward):,} {currency.value}**\n"
            f"条件：**{', '.join(sorted(selected)) if selected else 'なし'}**"
            + (f"\n累計OWO入金：{min_deposit:,}以上" if min_deposit else "")
            + (f"\n利用上限：{max_count:,}人" if max_count else "")
            + "\nWeb版Moreから引き換えできるよ。",
            ephemeral=True,
        )
    except sqlite3.IntegrityError:
        await interaction.response.send_message("そのコードは既に使われているよ。", ephemeral=True)
    except Exception:
        traceback.print_exc()
        msg = "コード作成に失敗したよ。"
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(
    name="all_cash",
    description="OWO残高ランキングを表示する（オーナー本人専用）",
)
async def all_cash_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    if interaction.guild is None:
        await interaction.response.send_message("このコマンドはサーバー内で使ってね。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        members = [
            member async for member in interaction.guild.fetch_members(limit=None)
            if not member.bot
        ]
    except Exception:
        print("[ALL CASH] メンバー取得に失敗。キャッシュを使用します。")
        traceback.print_exc()
        members = [member for member in interaction.guild.members if not member.bot]

    try:
        member_ids = [str(member.id) for member in members]
        owo_scores = {}
        if member_ids:
            with connect() as connection:
                with connection.cursor() as cursor:
                    placeholders = ",".join("?" for _ in member_ids)
                    cursor.execute(
                        f"SELECT user_id, balance FROM web_owo_balances WHERE user_id IN ({placeholders})",
                        tuple(str(member_id) for member_id in member_ids),
                    )
                    owo_scores = {str(row[0]): int(row[1] or 0) for row in cursor.fetchall()}
    except Exception:
        print("[ALL CASH] OWO残高の取得に失敗。")
        traceback.print_exc()
        await interaction.followup.send(
            "OWO残高を取得できなかったよ。少し待ってからもう一度試してね。",
            ephemeral=True,
        )
        return

    members.sort(
        key=lambda member: (
            -owo_scores.get(str(member.id), 0),
            member.display_name.casefold(),
        )
    )

    if not members:
        await interaction.followup.send("表示できるメンバーがいないよ。", ephemeral=True)
        return

    lines = []
    for number, member in enumerate(members, start=1):
        amount = owo_scores.get(str(member.id), 0)
        lines.append(f"`{number:>3}.` {member.mention} — **OWO {amount:,}**")

    pages = [
        "\n".join(lines[index:index + SCORE_LIST_PER_PAGE])
        for index in range(0, len(lines), SCORE_LIST_PER_PAGE)
    ]

    view = AllCashView(pages, interaction.user.id)
    await interaction.followup.send(embed=view.make_embed(), view=view, ephemeral=True)

# ==================================================
# 1. スロット用 View (もう一度回すボタン)
# ==================================================
class SlotView(discord.ui.View):
    def __init__(self, original_author_id, base_bet, line_choice):
        super().__init__(timeout=180)
        self.original_author_id = original_author_id
        self.base_bet = base_bet
        self.line_choice = line_choice

    @discord.ui.button(label="もう一度回す", style=discord.ButtonStyle.primary, emoji="🎰")
    async def spin_again(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.original_author_id:
            await interaction.response.send_message("他の人が回したスロのボタンは押せないよ！自分のコマンドで回してね。", ephemeral=True)
            return

        ctx = await interaction.client.get_context(interaction.message)
        ctx.author = interaction.user
        ctx.guild = interaction.guild

        await execute_slot(ctx, self.base_bet, self.line_choice, interaction=interaction)


# ==================================================
# 2. スロット実行の共通処理
# ==================================================
async def execute_slot(ctx, base_bet, line_choice, interaction=None):
    settings = get_server_settings(ctx.guild.id)
    allowed, reason = can_use_slot(ctx.author, settings)

    if not allowed:
        if interaction:
            await interaction.response.send_message(reason, ephemeral=True)
        else:
            await ctx.reply(reason, mention_author=False)
        return

    active_lines_count = line_choice
    total_bet = base_bet * line_choice

    # 1ラインあたりの賭け金上限は$30（ライン数に応じた合計額は許可）
    if base_bet > 30:
        msg = "スロットの最高賭け金は1ラインあたり **30 MTC** だよ。"
        if interaction:
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            await ctx.reply(msg, mention_author=False)
        return

    if total_bet <= 0:
        msg = "賭け金に使える残高がないよ。"
        if interaction:
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            await ctx.reply(msg, mention_author=False)
        return

    minimum = int(settings.get("min_bet", 1))
    if base_bet < minimum:
        msg = f"1ラインあたりの最低賭け金は **{money(minimum)}** だよ。"
        if interaction:
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            await ctx.reply(msg, mention_author=False)
        return

    current_score = get_score(ctx.author.id)
    if total_bet > current_score:
        msg = f"残高が足りないよ！\n必要額（総額）：**{money(total_bet)}**\n残高：**{money(current_score)}**"
        if interaction:
            await interaction.response.send_message(msg, ephemeral=True)
        else:
            await ctx.reply(msg, mention_author=False)
        return

    jp_contribution = max(1, int(total_bet * 0.1))
    add_jackpot_pool(jp_contribution)

    positions = [random.randrange(len(LANE_PATTERNS[index])) for index in range(3)]
    slot_positions[str(ctx.author.id)] = positions
    save_json(POSITIONS_FILE, slot_positions)

    weights = settings.get("weights", DEFAULT_WEIGHTS)
    grid = make_grid(positions, weights)
    
    paylines = get_paylines(grid, line_choice)

    # 777 / JACKPOT のリーチなら、右レーン停止前に少し間を作る
    special_reach = any(
        line[0] == line[1] and line[0] in ("7️⃣", "JP")
        for line in paylines
    )

    winning_symbol = None
    total_payout = 0
    hit_jackpot = False

    for line in paylines:
        if line[0] == line[1] == line[2]:
            sym = line[0]
            mult = settings.get("payouts", PAYOUTS).get(sym, PAYOUTS.get(sym, 0))
            total_payout += base_bet * mult
            winning_symbol = sym
            if sym == "JP":
                hit_jackpot = True

    jackpot_won_amount = 0
    if hit_jackpot:
        jackpot_won_amount = get_jackpot_pool()
        total_payout += jackpot_won_amount
        reset_jackpot_pool(10000)

    new_score = current_score - total_bet
    if total_payout > 0:
        new_score += total_payout

    set_score(ctx.author.id, new_score)
    profit = total_payout - total_bet

    house_result = transfer_to_house(
        player_id=ctx.author.id,
        profit=profit,
        guild_id=ctx.guild.id,
        game="slot",
    )

    profit_text = money_change(profit)

    # 表示専用のニアミス演出。抽選結果 grid と配当計算には一切触れない
    visual_grid = [row[:] for row in grid]
    payline_rows = []
    if line_choice >= 1:
        payline_rows.append((1, 1, 1))
    if line_choice >= 2:
        payline_rows.extend([(0, 0, 0), (2, 2, 2)])
    if line_choice >= 3:
        payline_rows.extend([(0, 1, 2), (2, 1, 0)])
    for row_positions in payline_rows:
        left_symbol = grid[row_positions[0]][0]
        middle_symbol = grid[row_positions[1]][1]
        right_symbol = grid[row_positions[2]][2]

        # 777 / JP の2つがリーチして外れた場合だけ、右レーンの隣の段に表示
        if (
            left_symbol == middle_symbol
            and left_symbol in ("7️⃣", "JP")
            and right_symbol != left_symbol
        ):
            right_payline_row = row_positions[2]
            near_row = right_payline_row - 1 if right_payline_row == 2 else right_payline_row + 1
            visual_grid[near_row][2] = left_symbol

    displayed_rows = [
        [display_symbol(symbol, ctx.guild, settings) for symbol in row]
        for row in visual_grid
    ]

    # ジャックポットのプール金額を数字絵文字に変換
    jp_pool_val = get_jackpot_pool()
    jp_pool_str = f"{jp_pool_val}"
    jp_nums = [number_emoji(ch) for ch in jp_pool_str]
    jp_display_parts = "<:emoji_20:1565598463154982972>" + "".join(jp_nums)

    # 桁数が大きくなっても小さくなってもエラーにならないように安全に処理
    bet_money_str = str(total_bet)[-3:].zfill(3)
    won_money_str = str(max(0, total_payout))[-5:].zfill(5)
    
    bal_str = str(abs(int(new_score)))
    if len(bal_str) > 11:
        bal_money_str = bal_str[-11:]
    else:
        bal_money_str = bal_str.zfill(11)

    b = [number_emoji(ch) for ch in bet_money_str]
    w = [number_emoji(ch) for ch in won_money_str]
    c = [number_emoji(ch) for ch in bal_money_str]

    left_top = "<:emoji_20:1564565447448199220>"
    left_mid = "<:emoji_22:1564567674162516089>"
    left_bot = "<:emoji_20:1564565432327741440>"

    right_top = "<:emoji_21:1564565471817244832>"
    right_mid = "<:emoji_22:1564567647927017522>"
    right_bot = "<:emoji_22:1564565484307877988>"

    bet_label_emoji = "<:emoji_24:1564584196926611516>"
    won_label_emoji = "<:emoji_27:1564590865165328455>"
    credit_label_emoji = "<:emoji_28:1564643181700849765>"
    gray_emoji = "<:emoji_25:1564584610820657203>"
    
    top_bottom_gray = f"{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}"
    divider_gray = f"{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}{gray_emoji}"

    # スロット盤面の右側（青線部分）にJP絵文字と数値を配置し、指定された箇所にグレーを配置
    slot_display = (
        f"{top_bottom_gray}\n"
        f"{left_top} {'|'.join(displayed_rows[0])} {right_top} {gray_emoji * (len(jp_nums) + 2)}\n"
        f"{left_mid} {'|'.join(displayed_rows[1])} {right_mid} {jp_display_parts}{gray_emoji}\n"
        f"{left_bot} {'|'.join(displayed_rows[2])} {right_bot} {gray_emoji * (len(jp_nums) + 2)}\n"
        f"{top_bottom_gray}\n"
        f"{bet_label_emoji}{b[0]}{b[1]}{b[2]}{gray_emoji}{won_label_emoji}{w[0]}{w[1]}{w[2]}{w[3]}{w[4]}{gray_emoji}{gray_emoji}\n"
        f"{divider_gray}\n"
        f"{credit_label_emoji}{c[0]}{c[1]}{c[2]}{c[3]}{c[4]}{c[5]}{c[6]}{c[7]}{c[8]}{c[9]}{c[10]}{gray_emoji}\n"
        f"{top_bottom_gray}"
    )


    if hit_jackpot:
        color = discord.Color.from_rgb(255, 215, 0)
    elif total_payout > 0:
        color = discord.Color.green()
    elif profit == 0:
        color = discord.Color.gold()
    else:
        color = discord.Color.red()

    embed = discord.Embed(description=slot_display, color=color)
    if hit_jackpot:
        embed.set_author(name="🎉 JACKPOT WINNER!! 🎉", icon_url=ctx.author.display_avatar.url if hasattr(ctx.author, "display_avatar") else None)

    view = SlotView(ctx.author.id, base_bet, line_choice)
    # 回転演出中は再スピンボタンを無効化
    view.spin_again.disabled = True

    # 通常起動・「もう一度回す」の両方で共通のリール演出を使う
    spin_emoji = "<a:emoji_34:1570925093058781264>"

    def make_reel_animation_embed(revealed_columns):
        reel_rows = []
        for row_index in range(3):
            cells = [
                displayed_rows[row_index][column_index]
                if column_index < revealed_columns
                else spin_emoji
                for column_index in range(3)
            ]
            reel_rows.append("|".join(cells))

        animation_display = (
            f"{top_bottom_gray}\n"
            f"{left_top} {reel_rows[0]} {right_top} {gray_emoji * 2}\n"
            f"{left_mid} {reel_rows[1]} {right_mid} {jp_display_parts}{gray_emoji}\n"
            f"{left_bot} {reel_rows[2]} {right_bot} {gray_emoji * 2}\n"
            f"{top_bottom_gray}\n"
            f"{bet_label_emoji}{b[0]}{b[1]}{b[2]}{gray_emoji}{won_label_emoji}{w[0]}{w[1]}{w[2]}{w[3]}{w[4]}{gray_emoji}{gray_emoji}\n"
            f"{divider_gray}\n"
            f"{credit_label_emoji}{c[0]}{c[1]}{c[2]}{c[3]}{c[4]}{c[5]}{c[6]}{c[7]}{c[8]}{c[9]}{c[10]}{gray_emoji}\n"
            f"{top_bottom_gray}"
        )
        # 回転中は結果を予想できないよう、右レーン停止まですべて灰色
        animation_embed = discord.Embed(
            description=animation_display,
            color=discord.Color.dark_grey(),
        )
        return animation_embed

    if interaction:
        # ボタンからの再スピンも同じメッセージを編集して演出する
        await interaction.response.edit_message(
            embed=make_reel_animation_embed(0),
            view=view,
        )
        await asyncio.sleep(0.3)
        await interaction.message.edit(embed=make_reel_animation_embed(1), view=view)
        await asyncio.sleep(0.3)
        await interaction.message.edit(embed=make_reel_animation_embed(2), view=view)
        if special_reach:
            await asyncio.sleep(0.8)
        await asyncio.sleep(0.3)
        view.spin_again.disabled = False
        await interaction.message.edit(embed=embed, view=view)
    else:
        spin_message = await ctx.reply(
            embed=make_reel_animation_embed(0),
            mention_author=False,
        )
        await asyncio.sleep(0.3)
        await spin_message.edit(embed=make_reel_animation_embed(1))
        await asyncio.sleep(0.3)
        await spin_message.edit(embed=make_reel_animation_embed(2))
        if special_reach:
            await asyncio.sleep(0.8)
        await asyncio.sleep(0.3)
        view.spin_again.disabled = False
        await spin_message.edit(embed=embed, view=view)

    displayed_grid = grid_text(grid, guild=ctx.guild, settings=settings)

    log_data = {
        "type": "slot",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": ctx.guild.id,
        "user_id": ctx.author.id,
        "username": str(ctx.author),
        "bet": total_bet,
        "payout": total_payout,
        "profit": profit,
        "balance": new_score,
        "grid": grid,
        "line_choice": line_choice,
        "emoji_mode": settings.get("emoji_mode", "unicode"),
    }

    if house_result is not None:
        log_data["house_change"] = house_result["change"]
        log_data["house_balance"] = house_result["after"]

    record_slot(log_data)

    log_description = (
        f"ユーザー：{ctx.author.mention} (`{ctx.author.id}`)\n"
        f"選択ライン：{line_choice} （{active_lines_count}ライン）\n"
        f"賭け金（総額）：**{money(total_bet)}**\n配当：**{money(total_payout)}**\n"
        f"収支：**{profit_text}**\n残高：**{money(new_score)}**\n"
    )

    if hit_jackpot:
        log_description += f"\n🏆 **ジャックポット獲得！賞金: {money(jackpot_won_amount)}**\n"

    log_description += f"\n{displayed_grid}"

    if house_result is not None:
        log_description += (
            f"\n\n胴元の残高変動：**{money_change(house_result['change'])}**\n"
            f"胴元の残高：**{house_result['after']}**"
        )

    await send_slot_log(
        ctx.guild,
        discord.Embed(title="🎰 スロットログ", description=log_description, color=color),
    )
    if profit > 0:
        await send_win_log(ctx.guild, ctx.author, "スロット", profit, total_payout, total_bet, f"当選絵柄: {winning_symbol or '複数'}" + (" / JACKPOT" if hit_jackpot else ""))


# ==================================================
# 3. .slot コマンド本体
# ==================================================
@bot.command(name="slot", aliases=["s"])
async def slot_command(ctx, bet_text: str, lines_text: str = "1"):
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return

    base_bet = resolve_bet(ctx.author.id, bet_text)
    if base_bet is None:
        await ctx.reply("賭け金は数字か `all` で指定してね。\n例：`.slot 3 3`", mention_author=False)
        return

    try:
        line_choice = int(lines_text)
        if line_choice not in (1, 2, 3):
            raise ValueError
    except ValueError:
        await ctx.reply("ライン数は `1`（真ん中）、`2`（上下中）、`3`（上下中＋斜め）のいずれかで指定してね。\n例：`.slot 3 3`", mention_author=False)
        return

    await execute_slot(ctx, base_bet, line_choice)

# ==================================================
# .scratch スクラッチゲーム
# ==================================================

SCRATCH_SYMBOLS = list("あいうえおかきくけこさしすせそたちつてとなにぬねのはひふへほまみむめもやゆよらりるれろわをん") + ["🤓"]
SCRATCH_USER_LOCKS = {}

def get_scratch_lock(user_id):
    user_id = int(user_id)
    if user_id not in SCRATCH_USER_LOCKS:
        SCRATCH_USER_LOCKS[user_id] = asyncio.Lock()
    return SCRATCH_USER_LOCKS[user_id]


def get_scratch_multiplier(result):
    # 100倍：指定された3文字の組み合わせ
    if result in ("あう🤓", "うお🤓", "おう🤓", "まんこ", "ちんこ", "うんこ"):
        return 100, "🎉 JACKPOT！"

    # 30倍：🤓が先頭または真ん中にある指定の組み合わせ
    if result in (
        "🤓あう", "🤓おう", "🤓うお",
        "あ🤓う", "お🤓う", "う🤓お",
    ):
        return 30, "🤓 BONUS！"

    # 10倍：3マスすべて同じ文字
    if result[0] == result[1] == result[2]:
        return 10, "🎊 3つ揃い！"

    # 3倍：同じ文字が隣り合って2つ
    if result[0] == result[1] or result[1] == result[2]:
        return 3, "✨ 2連続！"

    return 0, "はずれ"


@bot.command(name="scratch", aliases=["スクラッチ"])
async def scratch_command(ctx, bet_text: str = None):
    if ctx.author.bot:
        return
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return
    if bet_text is None:
        await ctx.reply("賭け金を指定してね！\n例：`.scratch 100` または `.scratch all`", mention_author=False)
        return

    bet = resolve_bet(ctx.author.id, bet_text)
    if bet is None or bet <= 0:
        await ctx.reply("賭け金は1以上の数字か `all` で指定してね。\n例：`.scratch 100`", mention_author=False)
        return

    lock = get_scratch_lock(ctx.author.id)
    async with lock:
        score_before = get_score(ctx.author.id)
        if bet > score_before:
            await ctx.reply(
                f"残高が足りないよ！\n必要額：**{money(bet)}**\n残高：**{money(score_before)}**",
                mention_author=False,
            )
            return

        result = "".join(random.choice(SCRATCH_SYMBOLS) for _ in range(3))
        multiplier, result_label = get_scratch_multiplier(result)
        returned = bet * multiplier
        profit = returned - bet
        score_after = score_before - bet + returned

        set_score(ctx.author.id, score_after)
        transfer_to_house(
            player_id=ctx.author.id,
            profit=profit,
            guild_id=ctx.guild.id,
            game="scratch",
        )

        record_coin({
            "type": "scratch",
            "timestamp": datetime.now(timezone.utc).timestamp(),
            "guild_id": ctx.guild.id,
            "user_id": ctx.author.id,
            "username": str(ctx.author),
            "bet": bet,
            "result": result,
            "multiplier": multiplier,
            "returned": returned,
            "profit": profit,
            "before": score_before,
            "after": score_after,
        })

    embed = discord.Embed(
        title="🎟️ スクラッチ結果",
        description=(
            f"**{ctx.author.display_name} の結果**\n\n"
            f"╭─────┬─────┬─────╮\n"
            f"│　**{result[0]}**　│　**{result[1]}**　│　**{result[2]}**　│\n"
            f"╰─────┴─────┴─────╯\n\n"
            f"**{result_label}**\n"
            f"倍率：**{multiplier}倍**\n"
            f"賭け金：**{money(bet)}**\n"
            f"返却：**{money(returned)}**\n"
            f"利益：**{money_change(profit)}**\n"
            f"残高：**{money(score_after)}**"
        ),
        color=discord.Color.gold() if multiplier >= 30 else (
            discord.Color.green() if multiplier > 0 else discord.Color.red()
        ),
    )
    await ctx.reply(embed=embed, mention_author=False)

    log_embed = discord.Embed(
        title="🎟️ スクラッチログ",
        description=(
            f"ユーザー：{ctx.author.mention} (`{ctx.author.id}`)\n"
            f"出目：**{result}**\n"
            f"倍率：**{multiplier}倍**\n"
            f"賭け金：**{money(bet)}**\n"
            f"返却：**{money(returned)}**\n"
            f"利益：**{money_change(profit)}**\n"
            f"残高：**{money(score_after)}**"
        ),
        color=discord.Color.gold(),
    )
    await send_coin_log(ctx.guild, log_embed)
    if profit > 0:
        await send_win_log(ctx.guild, ctx.author, "スクラッチ", profit, returned, bet, f"出目: {result} / 倍率: {multiplier}倍")


# ==================================================
# /decidecash 指定したユーザーの残高を設定
# ==================================================

@bot.tree.command(
    name="decidecash",
    description="指定したユーザーの残高を設定する（オーナー本人専用）",
)
@app_commands.describe(
    target="残高を設定する対象のユーザー",
    amount="設定する金額",
)
async def decidecash_command(interaction: discord.Interaction, target: discord.User, amount: int):
    if not await require_owner(interaction):
        return

    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    if target.bot:
        await interaction.response.send_message("Botの残高は設定できないよ。", ephemeral=True)
        return

    if amount < 0:
        await interaction.response.send_message("残高にマイナスの値は設定できないよ。", ephemeral=True)
        return

    try:
        before, after = web_update_owo_score(target.id, set_to=amount)
    except Exception:
        traceback.print_exc()
        await interaction.response.send_message("OWO残高の設定に失敗したよ。", ephemeral=True)
        return

    embed = discord.Embed(
        title="💰 残高設定",
        description=(
            f"対象：{target.mention}\n"
            f"設定金額：**{amount:,} OWO**\n"
            f"変更前：**{before:,} OWO**\n"
            f"実行者：{interaction.user.mention}"
        ),
        color=discord.Color.gold(),
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)

    # 履歴用データに記録
    record_coin({
        "type": "decidecash_owo",
        "currency": "OWO",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": interaction.guild.id,
        "user_id": target.id,
        "username": str(target),
        "actor_id": interaction.user.id,
        "actor_name": str(interaction.user),
        "amount": amount,
        "before": before,
        "after": amount,
    })

    # 固定ログチャンネルへ通知
    await send_coin_log(
        interaction.guild,
        discord.Embed(
            title="💰 Decidecashログ",
            description=(
                f"対象：{target.mention} (`{target.id}`)\n"
                f"実行者：{interaction.user.mention} (`{interaction.user.id}`)\n"
                f"設定金額：**{amount:,} OWO**\n"
                f"変更前：**{before:,} OWO**\n"
                f"変更後：**{amount:,} OWO**"
            ),
            color=discord.Color.gold(),
        ),
    )


# ==================================================
# .give ユーザー間送金（送信者の確認ボタン付き）
# ==================================================

class GiveConfirmView(discord.ui.View):
    def __init__(self, sender, recipient, amount):
        super().__init__(timeout=120)
        self.sender_id = sender.id
        self.sender = sender
        self.recipient = recipient
        self.amount = int(amount)
        self.completed = False
        self.message = None

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.sender_id:
            await interaction.response.send_message(
                "この送金を操作できるのは送信者だけだよ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="送る", style=discord.ButtonStyle.success)
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.completed:
            await interaction.response.send_message("この送金はすでに処理済みだよ。", ephemeral=True)
            return

        sender_before = get_score(self.sender_id)
        if sender_before < self.amount:
            self.completed = True
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(
                content="残高が足りないため、送金できなかったよ。",
                embed=None,
                view=self,
            )
            return

        # この時点で初めて残高を移動する
        recipient_before = get_score(self.recipient.id)
        sender_after = sender_before - self.amount
        recipient_after = recipient_before + self.amount
        self.completed = True
        set_score(self.sender_id, sender_after)
        set_score(self.recipient.id, recipient_after)

        for item in self.children:
            item.disabled = True

        embed = discord.Embed(
            title="✅ 送金完了",
            description=(
                f"送信者：{self.sender.mention}\n"
                f"受取人：{self.recipient.mention}\n"
                f"送金額：**{money(self.amount)}**\n"
                f"送信者の残高：**{money(sender_after)}**"
            ),
            color=discord.Color.green(),
        )
        await interaction.response.edit_message(content=None, embed=embed, view=self)

        record_coin({
            "type": "give",
            "timestamp": datetime.now(timezone.utc).timestamp(),
            "guild_id": interaction.guild.id if interaction.guild else None,
            "user_id": self.sender_id,
            "username": str(self.sender),
            "recipient_id": self.recipient.id,
            "recipient_name": str(self.recipient),
            "amount": self.amount,
            "sender_before": sender_before,
            "sender_after": sender_after,
            "recipient_before": recipient_before,
            "recipient_after": recipient_after,
        })

        if interaction.guild is not None:
            await send_coin_log(
                interaction.guild,
                discord.Embed(
                    title="💸 Give送金ログ",
                    description=(
                        f"送信者：{self.sender.mention} (`{self.sender_id}`)\n"
                        f"受取人：{self.recipient.mention} (`{self.recipient.id}`)\n"
                        f"送金額：**{money(self.amount)}**\n"
                        f"送金後残高：**{money(sender_after)}**\n"
                        f"受取後残高：**{money(recipient_after)}**"
                    ),
                    color=discord.Color.blurple(),
                ),
            )

    @discord.ui.button(label="送らない", style=discord.ButtonStyle.danger)
    async def cancel_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if self.completed:
            await interaction.response.send_message("この送金はすでに処理済みだよ。", ephemeral=True)
            return

        self.completed = True
        for item in self.children:
            item.disabled = True
        await interaction.response.edit_message(
            content="送金をキャンセルしたよ。残高は変わっていないよ。",
            embed=None,
            view=self,
        )

    async def on_timeout(self):
        if self.completed:
            return
        self.completed = True
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(
                    content="確認時間が過ぎたため、送金をキャンセルしたよ。残高は変わっていないよ。",
                    embed=None,
                    view=self,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass


@bot.command(name="give")
async def give_command(ctx: commands.Context, member: discord.Member, amount_text: str):
    """他のメンバーへ残高を送る（例：.give @user 100）"""
    if ctx.guild is None:
        await ctx.reply("サーバー内で使ってね。", mention_author=False)
        return

    if member.bot:
        await ctx.reply("Botには送金できないよ。", mention_author=False)
        return

    if member.id == ctx.author.id:
        await ctx.reply("自分自身には送金できないよ。", mention_author=False)
        return

    try:
        amount = parse_money_text(amount_text)
    except (TypeError, ValueError):
        await ctx.reply("金額は数字で入力してね。例：`.give @user 100`", mention_author=False)
        return

    if amount <= 0:
        await ctx.reply("送金額は1以上を指定してね。", mention_author=False)
        return

    current_score = get_score(ctx.author.id)
    if current_score < amount:
        await ctx.reply(
            f"残高が足りないよ。\n現在の残高：**{money(current_score)}**\n送金額：**{money(amount)}**",
            mention_author=False,
        )
        return

    view = GiveConfirmView(ctx.author, member, amount)
    embed = discord.Embed(
        title="💸 送金の確認",
        description=(
            f"送信者：{ctx.author.mention}\n"
            f"受取人：{member.mention}\n"
            f"送金額：**{money(amount)}**\n"
            f"現在の残高：**{money(current_score)}**\n\n"
            "この内容で送金する？\n"
            "「送る」を押すまで残高は変わらないよ。"
        ),
        color=discord.Color.gold(),
    )
    view.message = await ctx.reply(embed=embed, view=view, mention_author=False)


# ==================================================
# /add_owo Web版OWOスコア追加（オーナー専用）
# ==================================================

@bot.tree.command(
    name="add_owo",
    description="Web版のOWOスコアを指定したメンバーに追加する（オーナー専用）",
)
@app_commands.describe(
    member="追加先のメンバー",
    amount="追加するOWOスコア",
)
async def add_owo_command(
    interaction: discord.Interaction,
    member: discord.Member,
    amount: app_commands.Range[int, 1, 2_000_000_000],
):
    if not await require_owner(interaction):
        return
    if member.bot:
        await interaction.response.send_message("Botアカウントには追加できないよ。", ephemeral=True)
        return
    if not TURSO_DATABASE_URL:
        await interaction.response.send_message("Tursoデータベースに接続できないよ。", ephemeral=True)
        return

    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_owo_balances (
                        user_id TEXT PRIMARY KEY,
                        balance BIGINT NOT NULL DEFAULT 0,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    INSERT INTO web_owo_balances (user_id, balance, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id) DO UPDATE
                    SET balance = web_owo_balances.balance + EXCLUDED.balance,
                        updated_at = CURRENT_TIMESTAMP
                    RETURNING balance
                """, (str(member.id), int(amount)))
                after = int(cursor.fetchone()[0])
        before = after - int(amount)
    except Exception:
        print("[ADD OWO COMMAND ERROR]")
        traceback.print_exc()
        await interaction.response.send_message("OWOスコアの追加に失敗したよ。", ephemeral=True)
        return

    embed = discord.Embed(
        title="🟣 Web OWO Score Added",
        description=(
            f"対象：{member.mention}\n"
            f"追加：**+{int(amount):,} OWO**\n"
            f"変更前：**{before:,} OWO**\n"
            f"変更後：**{after:,} OWO**"
        ),
        color=discord.Color.from_rgb(160, 92, 220),
    )
    await interaction.response.send_message(embed=embed, ephemeral=True)


# ==================================================
# /payment 残高の増減（スラッシュコマンド版）
# ==================================================

@bot.tree.command(
    name="payment",
    description="指定したメンバーの残高を増減させる（オーナー本人専用）",
)
@app_commands.describe(
    member="対象のメンバー",
    amount="変更する金額（プラスまたはマイナス）",
)
async def payment_command(interaction: discord.Interaction, member: discord.Member, amount: int):
    if not await require_owner(interaction):
        return

    if interaction.guild is None:
        await interaction.response.send_message("このコマンドはサーバー内で使ってね。", ephemeral=True)
        return

    if member.bot:
        await interaction.response.send_message("Botには送金できないよ。", ephemeral=True)
        return

    if amount == 0:
        await interaction.response.send_message("金額は0以外にしてね。", ephemeral=True)
        return

    try:
        before, after = web_update_owo_score(member.id, change=amount)
    except ValueError:
        before = web_read_owo_score(member.id)
        await interaction.response.send_message(
            f"OWO残高が足りないよ。現在：**{before:,} OWO**", ephemeral=True
        )
        return
    except Exception:
        traceback.print_exc()
        await interaction.response.send_message("OWO残高の更新に失敗したよ。", ephemeral=True)
        return

    embed = discord.Embed(
        title="💸 Payment",
        description=(
            f"対象：{member.mention}\n変更額：**{amount:+,} OWO**\n"
            f"変更前：**{before:,} OWO**\n変更後：**{after:,} OWO**\n"
            f"実行者：{interaction.user.mention}"
        ),
        color=discord.Color.blurple(),
    )
    
    await interaction.response.send_message(embed=embed, ephemeral=True)

    record_coin({
        "type": "payment_owo",
        "currency": "OWO",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": interaction.guild.id,
        "user_id": member.id,
        "username": str(member),
        "actor_id": interaction.user.id,
        "actor_name": str(interaction.user),
        "amount": amount,
        "before": before,
        "after": after,
    })

    await send_coin_log(
        interaction.guild,
        discord.Embed(
            title="💸 Paymentログ",
            description=(
                f"対象：{member.mention} (`{member.id}`)\n"
                f"実行者：{interaction.user.mention} (`{interaction.user.id}`)\n"
                f"変更額：**{amount:+,} OWO**\n"
                f"変更前：**{before:,} OWO**\n変更後：**{after:,} OWO**"
            ),
            color=discord.Color.blurple(),
        ),
    )


# ==================================================
# .help / .mhelp
# ==================================================

@bot.command(name="mhelp", aliases=["help"])
async def help_command(ctx):
    embed = discord.Embed(
        title="📖 コマンド一覧",
        description=(
            "**💰 残高・送金**\n"
            "`.cash` / `.bal` — 自分の残高を確認\n"
            "`.cash @ユーザー` — 相手の残高を確認\n"
            "`.give @ユーザー 金額` — 相手に送金（確認ボタン付き）\n"
            "`.daily` — ログインボーナスを受け取る\n\n"
            "**🎮 ゲーム**\n"
            "`.slot 賭け金 [ライン数]` — スロット（`.s`でも可）\n"
            "`.slothelp` — スロットの遊び方\n"
            "`.jackpot` / `.jp` — ジャックポットの積立額を確認\n"
            "`.color 賭け金` — 🌝🌚の2択ゲーム（`.cl`でも可）\n"
            "`.mine 賭け金 サイズ 爆弾数` — マインズ（`.m`でも可）\n"
            "`.mdice 賭け金 色` — 色ダイス（r/b/y/o/g/p）\n"
            "`.bj 賭け金` — ブラックジャック\n"
            "`.r 賭け金 対象` — ルーレット（数字0〜36・色・奇偶など）\n"
            "`.hl [賭け金]` — HIGH&LOW（省略時100、`all`対応）\n"
            "`.th 賭け金 1〜9` — TREASURE HUNT\n\n"
            "**📖 ヘルプ**\n"
            "`.mhelp` / `.help` — このコマンド一覧を表示"
        ),
        color=discord.Color.blurple(),
    )
    await ctx.reply(embed=embed, mention_author=False)

# ==================================================
# .Mbot help
# ==================================================

@bot.group(name="Mbot", invoke_without_command=True)
async def mbot_group(ctx):
    await ctx.reply("サブコマンドを指定してね。例：`.Mbot help`")

@mbot_group.command(name="help")
async def mbot_help(ctx):
    await ctx.reply("ウンコブリー")

# ==================================================
# ログチャンネル選択UI
# ==================================================

class LogChannelSelect(discord.ui.ChannelSelect):
    def __init__(self):
        super().__init__(
            placeholder="ログ送信先は固定されています",
            channel_types=[discord.ChannelType.text],
            min_values=1,
            max_values=1,
        )

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        if not await require_owner(interaction):
            return

        await interaction.response.send_message(
            "ログ送信先は固定されているよ。\n"
            f"スロットログ・Paymentログ・ログインボーナス共通：<#{LOG_CHANNEL_ID}>",
            ephemeral=True,
        )

class LogChannelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(LogChannelSelect())

# ==================================================
# /log panel
# ==================================================

log_group = app_commands.Group(name="log", description="ログ設定")

@log_group.command(name="panel", description="固定ログ送信先を確認する（オーナー本人専用）")
async def log_panel(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    channel = bot.get_channel(LOG_CHANNEL_ID)

    embed = discord.Embed(
        title="📝 固定ログ送信先",
        description=(
            "スロットログ・Paymentログ・ログインボーナスは、"
            "次のチャンネルに送信されるよ。\n\n"
            f"<#{LOG_CHANNEL_ID}>\n\nチャンネルID：`{LOG_CHANNEL_ID}`"
        ),
        color=discord.Color.blurple(),
    )

    embed.add_field(
        name="状態",
        value=(
            "固定チャンネルを取得できました。"
            if channel is not None
            else "チャンネルを取得できません。IDとBotの権限を確認してね。"
        ),
        inline=False,
    )

    await interaction.response.send_message(embed=embed, ephemeral=True)

bot.tree.add_command(log_group)

# ==================================================
# /casino win log — Web版・Discord版共通の勝利ログ送信先
# ==================================================
casino_group = app_commands.Group(name="casino", description="Mbot ROYALの設定")
casino_win_group = app_commands.Group(name="win", description="勝利ログ設定", parent=casino_group)

@casino_win_group.command(name="log", description="勝利ログの送信先チャンネルを設定する")
@app_commands.describe(channel="Web版・Discord版の勝利ログを送るチャンネル")
async def casino_win_log(interaction: discord.Interaction, channel: discord.TextChannel):
    if not await require_owner(interaction):
        return
    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で実行してね。", ephemeral=True)
        return
    me = interaction.guild.me
    permissions = channel.permissions_for(me) if me else None
    if permissions is None or not permissions.send_messages or not permissions.embed_links:
        await interaction.response.send_message("そのチャンネルにメッセージ送信・埋め込みリンクの権限が必要だよ。", ephemeral=True)
        return
    try:
        await set_win_log_channel_id(channel.id)
    except Exception:
        await interaction.response.send_message("Tursoへの保存に失敗したよ。ログを確認してね。", ephemeral=True)
        traceback.print_exc()
        return
    success_message = f"✅ 勝利ログの送信先を {channel.mention} に設定したよ。\nWeb版・Discord版の両方で、純利益がプラスになった勝利だけを送信するよ。"
    if interaction.response.is_done():
        await interaction.followup.send(success_message, ephemeral=True)
    else:
        await interaction.response.send_message(success_message, ephemeral=True)

bot.tree.add_command(casino_group)

# ==================================================
# .slothelp スロットの説明
# ==================================================

@bot.command(name="slothelp", aliases=["スロットヘルプ", "slot_help"])
async def slot_help_command(ctx):
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return

    settings = get_server_settings(ctx.guild.id)
    minimum = int(settings.get("min_bet", 1))

    embed = discord.Embed(
        title="🎰 スロットの遊び方・ルール",
        description=(
            "選んだライン数に応じて、当たり判定のラインと総賭け金が変わるよ！\n\n"
            "**【コマンドの使い方】**\n"
            "`.slot 賭け金 ライン数`\n"
            "例：`.slot 100 2` （1ラインあたり100コインで、2を指定）\n\n"
            "**【選べるライン数】**\n"
            "* **`1`（1ライン）**: 真ん中の横1列（総賭け金 = 1倍）\n"
            "* **`2`（3ライン）**: 上・中・下の横3列（総賭け金 = 3倍）\n"
            "* **`3`（5ライン）**: 上・中・下 ＋ 斜め2本（総賭け金 = 5倍）\n\n"
            "**【配当倍率】**\n"
            "* 🍒 ＝ **2倍**\n"
            "* 🍋 ＝ **3倍**\n"
            "* 🔔 ＝ **5倍**\n"
            "* 💣 ＝ **20倍**\n"
            "* ⭐ ＝ **10倍**\n"
            "* 7️⃣ ＝ **50倍**\n"
            f"* <:emoji_20:1565598463154982972> ＝ **100倍 ＋ ジャックポット全額**\n\n"
            f"※1ラインあたりの最低賭け金：**{money(minimum)}**\n"
            "※所持金を全額賭けたいときは、数字の代わりに `all` が使えるよ！"
        ),
        color=discord.Color.gold(),
    )
    await ctx.reply(embed=embed, mention_author=False)

# ==================================================
# /setting モーダル・サブメニュー（スロット詳細設定対応版）
# ==================================================

# --- 賭け金設定 ---
class GameBetSettingModal(discord.ui.Modal):
    def __init__(self, game_key, game_name, current_limits=None):
        self.game_key = game_key
        self.game_name = game_name
        current_limits = current_limits or {"min": 0, "max": "inf"}
        current_min = str(current_limits.get("min", 0))
        current_max = str(current_limits.get("max", "inf"))
        super().__init__(title=f"{game_name}の賭け金設定")

        self.min_bet_input = discord.ui.TextInput(
            label="最低賭け金（0以上の整数）",
            placeholder="例：0",
            default=current_min,
            required=True,
            min_length=1,
            max_length=15,
        )
        self.max_bet_input = discord.ui.TextInput(
            label="最高賭け金（整数 または inf で無制限）",
            placeholder="例：10000 または inf",
            default=current_max,
            required=True,
            min_length=1,
            max_length=15,
        )

        self.add_item(self.min_bet_input)
        self.add_item(self.max_bet_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return

        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        try:
            min_val = int(str(self.min_bet_input.value).strip())
            if min_val < 0:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("最低賭け金は0以上の整数で入力してね。", ephemeral=True)
            return

        max_raw = str(self.max_bet_input.value).strip().lower()
        if max_raw in ("inf", "infinity", "無制限"):
            max_val = "inf"
        else:
            try:
                max_val = int(max_raw)
                if max_val < min_val:
                    await interaction.response.send_message("最高賭け金は最低賭け金以上の数値にしてね。", ephemeral=True)
                    return
            except ValueError:
                await interaction.response.send_message("最高賭け金は整数、または無制限にする場合は `inf` と入力してね。", ephemeral=True)
                return

        settings = get_server_settings(interaction.guild.id)
        if "bet_limits" not in settings or not isinstance(settings["bet_limits"], dict):
            settings["bet_limits"] = {}

        settings["bet_limits"][self.game_key] = {
            "min": min_val,
            "max": max_val
        }
        if self.game_key == "slot":
            settings["min_bet"] = min_val

        save_server_settings(interaction.guild.id)

        max_text = "無制限 (inf)" if max_val == "inf" else money(max_val)
        await interaction.response.send_message(
            f"**{self.game_name}** の賭け金設定を変更したよ！\n"
            f"最低賭け金：**{money(min_val)}**\n"
            f"最高賭け金：**{max_text}**",
            ephemeral=True,
        )

class GameSelectForBetView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.select(
        placeholder="対象のゲームを選択してね",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="スロット", value="slot", emoji="🎰"),
            discord.SelectOption(label="カラー", value="color", emoji="🌝"),
            discord.SelectOption(label="ブラックジャック", value="bj", emoji="🃏"),
            discord.SelectOption(label="ルーレット", value="roulette", emoji="🎡"),  # 👈 追加
        ]
    )
    async def select_callback(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_owner(interaction):
            return

        game_map = {
            "slot": "スロット",
            "color": "カラー",
            "bj": "ブラックジャック",
            "roulette": "ルーレット",  # 👈 追加
        }
        chosen_key = select.values[0]
        chosen_name = game_map[chosen_key]

        await interaction.response.send_modal(GameBetSettingModal(chosen_key, chosen_name))

# --- 出目排出確率設定 ---
class WeightsSettingModal(discord.ui.Modal):
    def __init__(self, current_weights):
        super().__init__(title="出目排出確率の設定")

        current_value = ",".join(
            f"{symbol}={current_weights.get(symbol, 0)}"
            for symbol in SYMBOLS
        )

        self.weights_input = discord.ui.TextInput(
            label="絵柄ごとの比率",
            placeholder="🍒=20,🍋=20,⭐=20,🔔=20,7️⃣=20,💣=20,JP=5",
            default=current_value,
            required=True,
            max_length=200,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.weights_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return

        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        raw = str(self.weights_input.value).strip()
        parsed = {}

        try:
            for part in raw.split(","):
                if "=" not in part:
                    raise ValueError

                symbol, value = part.split("=", 1)
                symbol = symbol.strip()
                value = int(value.strip())

                if symbol not in SYMBOLS or value < 0 or value > 1000:
                    raise ValueError

                parsed[symbol] = value

            if any(symbol not in parsed for symbol in SYMBOLS) or sum(parsed.values()) <= 0:
                raise ValueError

        except ValueError:
            await interaction.response.send_message(
                "入力形式が正しくないよ。\n"
                "例：`🍒=20,🍋=20,⭐=20,🔔=20,7️⃣=20,💣=20,JP=5`\n"
                "各数値は0〜1000で、合計を1以上にしてね。",
                ephemeral=True,
            )
            return

        settings = get_server_settings(interaction.guild.id)
        settings["weights"] = parsed
        save_server_settings(interaction.guild.id)

        await interaction.response.send_message(            embed=discord.Embed(
                title="🎰 出現比率を更新したよ",
                description=get_weights_text(parsed),
                color=discord.Color.green(),            ),
            ephemeral=True,
        )


# --- ペイアウト倍率設定 ---
class PayoutsSettingModal(discord.ui.Modal):
    def __init__(self, current_payouts):
        super().__init__(title="ペイアウト倍率の設定")

        current_value = ",".join(
            f"{symbol}={current_payouts.get(symbol, PAYOUTS.get(symbol, 0))}"
            for symbol in SYMBOLS
        )

        self.payouts_input = discord.ui.TextInput(
            label="各絵柄が揃った時の配当倍率",
            placeholder="🍒=5,🍋=8,🔔=10,⭐=25,7️⃣=45,💣=35,JP=75",
            default=current_value,
            required=True,
            max_length=200,
            style=discord.TextStyle.paragraph,
        )
        self.add_item(self.payouts_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return

        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        raw = str(self.payouts_input.value).strip()
        parsed = {}

        try:
            for part in raw.split(","):
                if "=" not in part:
                    raise ValueError

                symbol, value = part.split("=", 1)
                symbol = symbol.strip()
                value = int(value.strip())

                if symbol not in SYMBOLS or value < 0:
                    raise ValueError

                parsed[symbol] = value

            if any(symbol not in parsed for symbol in SYMBOLS):
                raise ValueError

        except ValueError:
            await interaction.response.send_message(
                "入力形式が正しくないよ。\n"
                "例：`🍒=5,🍋=8,🔔=10,⭐=25,7️⃣=45,💣=35,JP=75`\n"
                "各倍率は0以上の整数で入力してね。",
                ephemeral=True,
            )
            return

        settings = get_server_settings(interaction.guild.id)
        settings["payouts"] = parsed
        save_server_settings(interaction.guild.id)

        # グローバル変数 PAYOUTS も更新（サーバー個別に反映）
        PAYOUTS.update(parsed)

        payout_text = "\n".join(f"{s}：{v}倍" for s, v in parsed.items())
        await interaction.response.send_message(
            embed=discord.Embed(
                title="💰 ペイアウト倍率を更新したよ",
                description=payout_text,
                color=discord.Color.green(),
            ),
            ephemeral=True,
        )


# --- JP初期値設定（カラーJP拡張対応） ---
class JPInitialSettingModal(discord.ui.Modal):
    def __init__(self, jp_key="red", jp_name="RED JP"):
        self.jp_key = jp_key
        self.jp_name = jp_name
        super().__init__(title=f"{jp_name} 初期値の設定")

        self.initial_input = discord.ui.TextInput(
            label=f"{jp_name} の初期積立金額",
            placeholder="例：10000",
            default="10000",
            required=True,
            min_length=1,
            max_length=15,
        )
        self.add_item(self.initial_input)

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return

        try:
            val = int(str(self.initial_input.value).strip())
            if val < 0:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("金額は0以上の整数で入力してね。", ephemeral=True)
            return

        # JPデータの更新
        jackpot_data[f"initial_{self.jp_key}"] = val
        save_json(JACKPOT_FILE, jackpot_data)

        await interaction.response.send_message(
            f"**{self.jp_name}** の初期金額を **{money(val)}** に設定したよ！\n"
            f"※次回JPリセット（当選時）からこの初期値が適用されます。",
            ephemeral=True,
        )


class JPColorSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.select(
        placeholder="設定したいJPを選択してね",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="RED JP", value="red", description="RED JPの初期金額を設定", emoji="🔴"),
            # 将来追加する場合の例:
            # discord.SelectOption(label="BLUE JP", value="blue", description="BLUE JPの初期金額を設定", emoji="🔵"),
        ]
    )
    async def select_callback(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_owner(interaction):
            return

        jp_map = {
            "red": "RED JP",
            # "blue": "BLUE JP",
        }
        chosen_key = select.values[0]
        chosen_name = jp_map[chosen_key]

        await interaction.response.send_modal(JPInitialSettingModal(chosen_key, chosen_name))


# --- スロットサブメニュー選択View ---
class SlotSubMenuSelectView(discord.ui.View):
    def __init__(self, current_settings):
        super().__init__(timeout=180)
        self.current_settings = current_settings

    @discord.ui.select(
        placeholder="スロットの変更項目を選んでね",
        min_values=1,
        max_values=1,
        options=[
            discord.SelectOption(label="出目排出確率", description="絵柄ごとの出現比率を変更", value="weights", emoji="🎲"),
            discord.SelectOption(label="ペイアウト倍率", description="揃った時の獲得倍率を変更", value="payouts", emoji="💰"),
            discord.SelectOption(label="JP", description="ジャックポットの初期値を設定", value="jp", emoji="🎰"),
        ]
    )
    async def select_callback(self, interaction: discord.Interaction, select: discord.ui.Select):
        if not await require_owner(interaction):
            return

        chosen = select.values[0]
        if chosen == "weights":
            await interaction.response.send_modal(WeightsSettingModal(self.current_settings.get("weights", DEFAULT_WEIGHTS)))
        elif chosen == "payouts":
            current_p = self.current_settings.get("payouts", PAYOUTS)
            await interaction.response.send_modal(PayoutsSettingModal(current_p))
        elif chosen == "jp":
            await interaction.response.send_message(
                "設定するジャックポットを選択してね。",
                view=JPColorSelectView(),
                ephemeral=True
            )


# ==================================================
# /setting メイン選択メニュー
# ==================================================

class MineSettingsModal(discord.ui.Modal):
    def __init__(self, settings):
        super().__init__(title="MINE設定")
        self.sizes_input = discord.ui.TextInput(
            label="起動できる盤面（3 / 4 / 3,4）",
            default=",".join(str(x) for x in settings.get("mine_sizes", [3, 4])),
            required=True,
            max_length=5,
        )
        self.rate_input = discord.ui.TextInput(
            label="基本配当係数（初期値0.85）",
            default=str(settings.get("mine_base_multiplier", 0.85)),
            required=True,
            max_length=8,
        )
        self.add_item(self.sizes_input)
        self.add_item(self.rate_input)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        try:
            sizes = sorted(set(int(x.strip()) for x in self.sizes_input.value.split(",")))
            rate = float(self.rate_input.value.strip())
            if not sizes or any(x not in (3, 4) for x in sizes) or not 0.01 <= rate <= 5:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("盤面は 3 / 4 / 3,4、配当係数は0.01〜5で入力してね。", ephemeral=True)
            return
        settings = get_server_settings(interaction.guild.id)
        settings["mine_sizes"] = sizes
        settings["mine_base_multiplier"] = rate
        save_server_settings(interaction.guild.id)
        await interaction.response.send_message(
            f"💣 MINE設定を更新！\n起動盤面：{', '.join(str(x) + '×' + str(x) for x in sizes)}\n基本配当係数：{rate:g}",
            ephemeral=True,
        )


class THChanceSettingsModal(discord.ui.Modal):
    def __init__(self, settings):
        super().__init__(title="TH出現率設定")
        self.rock = discord.ui.TextInput(label="石の出現率（%）", default=str(settings.get("th_rock_chance", 50)), max_length=3)
        self.diamond = discord.ui.TextInput(label="ダイヤの出現率（%）", default=str(settings.get("th_diamond_chance", 70)), max_length=3)
        self.chest = discord.ui.TextInput(label="宝箱の出現率（%）", default=str(settings.get("th_chest_chance", 25)), max_length=3)
        for item in (self.rock, self.diamond, self.chest):
            self.add_item(item)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        try:
            values = [int(item.value.strip()) for item in (self.rock, self.diamond, self.chest)]
            if any(x < 0 or x > 100 for x in values):
                raise ValueError
        except ValueError:
            await interaction.response.send_message("出現率は0〜100の整数で入力してね。", ephemeral=True)
            return
        settings = get_server_settings(interaction.guild.id)
        settings["th_rock_chance"], settings["th_diamond_chance"], settings["th_chest_chance"] = values
        save_server_settings(interaction.guild.id)
        await interaction.response.send_message(f"石：{values[0]}% / ダイヤ：{values[1]}% / 宝箱：{values[2]}%", ephemeral=True)


class THPayoutSettingsModal(discord.ui.Modal):
    def __init__(self, settings):
        super().__init__(title="TH配当設定")
        payouts = settings.get("th_diamond_payouts", {"small": 5, "medium": 15, "big": 75})
        self.green_min = discord.ui.TextInput(label="Green最低倍率", default=str(settings.get("th_green_min_multiplier", 9)), max_length=5)
        self.green_max = discord.ui.TextInput(label="Green最高倍率", default=str(settings.get("th_green_max_multiplier", 15)), max_length=5)
        self.small = discord.ui.TextInput(label="Small Dia倍率", default=str(payouts.get("small", 5)), max_length=5)
        self.medium = discord.ui.TextInput(label="Medium Dia倍率", default=str(payouts.get("medium", 15)), max_length=5)
        self.big = discord.ui.TextInput(label="BIG Dia倍率", default=str(payouts.get("big", 75)), max_length=5)
        for item in (self.green_min, self.green_max, self.small, self.medium, self.big):
            self.add_item(item)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        try:
            values = [int(item.value.strip()) for item in (self.green_min, self.green_max, self.small, self.medium, self.big)]
            if any(x < 1 or x > 10000 for x in values) or values[1] < values[0]:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("倍率は1〜10000の整数。Green最高倍率は最低倍率以上にしてね。", ephemeral=True)
            return
        settings = get_server_settings(interaction.guild.id)
        settings["th_green_min_multiplier"] = values[0]
        settings["th_green_max_multiplier"] = values[1]
        settings["th_diamond_payouts"] = {"small": values[2], "medium": values[3], "big": values[4]}
        save_server_settings(interaction.guild.id)
        await interaction.response.send_message(
            f"Green：{values[0]}〜{values[1]}倍 / Small：{values[2]}倍 / Medium：{values[3]}倍 / BIG：{values[4]}倍",
            ephemeral=True,
        )


class THChestPayoutModal(discord.ui.Modal):
    def __init__(self, settings):
        super().__init__(title="TH宝箱配当設定")
        self.multiplier = discord.ui.TextInput(label="宝箱の倍率", default=str(settings.get("th_chest_payout", 150)), max_length=5)
        self.add_item(self.multiplier)

    async def on_submit(self, interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        try:
            value = int(self.multiplier.value.strip())
            if not 1 <= value <= 10000:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("倍率は1〜10000の整数で入力してね。", ephemeral=True)
            return
        settings = get_server_settings(interaction.guild.id)
        settings["th_chest_payout"] = value
        save_server_settings(interaction.guild.id)
        await interaction.response.send_message(f"宝箱の配当を {value}倍 に変更したよ。", ephemeral=True)


class THSettingSelectView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.select(
        placeholder="THで変更する項目を選んでね",
        options=[
            discord.SelectOption(label="出現率", value="chance", emoji="🪨"),
            discord.SelectOption(label="通常配当", value="payout", emoji="💎"),
            discord.SelectOption(label="宝箱配当", value="chest", emoji="🪎"),
        ],
        min_values=1,
        max_values=1,
    )
    async def select_callback(self, interaction, select):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        settings = get_server_settings(interaction.guild.id)
        selected = select.values[0]
        if selected == "chance":
            await interaction.response.send_modal(THChanceSettingsModal(settings))
        elif selected == "payout":
            await interaction.response.send_modal(THPayoutSettingsModal(settings))
        else:
            await interaction.response.send_modal(THChestPayoutModal(settings))


class SimpleGameSettingView(discord.ui.View):
    def __init__(self, game_key, game_name):
        super().__init__(timeout=180)
        self.game_key = game_key
        self.game_name = game_name
        if game_key not in ("hl", "bj"):
            self.remove_item(self.card_mode_button)

    @discord.ui.button(label="最低・最高賭け金を変更", emoji="🪙", style=discord.ButtonStyle.primary)
    async def bet_button(self, interaction, button):
        if not await require_owner(interaction):
            return
        current_limits = None
        if interaction.guild is not None:
            settings = get_server_settings(interaction.guild.id)
            current_limits = settings.get("bet_limits", {}).get(
                self.game_key, {"min": 0, "max": "inf"}
            )
        await interaction.response.send_modal(
            GameBetSettingModal(self.game_key, self.game_name, current_limits)
        )

    @discord.ui.button(label="カード表示：絵文字／写真を切り替え", emoji="🃏", style=discord.ButtonStyle.secondary)
    async def card_mode_button(self, interaction, button):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        settings = get_server_settings(interaction.guild.id)
        mode_key = f"{self.game_key}_card_mode"
        current_mode = settings.get(mode_key, "photo" if self.game_key == "hl" else "emoji")
        new_mode = "photo" if current_mode == "emoji" else "emoji"
        settings[mode_key] = new_mode
        save_server_settings(interaction.guild.id)

        mode_name = "写真（カード画像）" if new_mode == "photo" else "絵文字"
        await interaction.response.send_message(
            f"**{self.game_name}** のカード表示を **{mode_name}** に変更したよ！\n"
            "次に開始するゲームから反映されるよ。",
            ephemeral=True,
        )


class SettingActionSelect(discord.ui.Select):
    def __init__(self):
        options = [
            discord.SelectOption(label="HL", description="ハイ＆ローの設定", value="hl", emoji="🃏"),
            discord.SelectOption(label="BJ", description="ブラックジャックの設定", value="bj", emoji="♠️"),
            discord.SelectOption(label="SLOT", description="確率・倍率・JPの設定", value="slot", emoji="🎰"),
            discord.SelectOption(label="MINE", description="盤面サイズ・基本配当の設定", value="mine", emoji="💣"),
            discord.SelectOption(label="COLOR", description="カラーゲームの設定", value="color", emoji="🌝"),
            discord.SelectOption(label="TH", description="出現率・配当の設定", value="th", emoji="⛏️"),
        ]
        super().__init__(placeholder="設定するゲームを選んでね", min_values=1, max_values=1, options=options)

    async def callback(self, interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        selected = self.values[0]
        settings = get_server_settings(interaction.guild.id)
        if selected == "slot":
            await interaction.response.send_message("SLOTの設定項目を選んでね。", view=SlotSubMenuSelectView(settings), ephemeral=True)
        elif selected == "mine":
            await interaction.response.send_modal(MineSettingsModal(settings))
        elif selected == "th":
            await interaction.response.send_message("THの設定項目を選んでね。", view=THSettingSelectView(), ephemeral=True)
        else:
            names = {"hl": "ハイ＆ロー", "bj": "ブラックジャック", "color": "カラー"}
            await interaction.response.send_message(
                f"{names[selected]}の設定を選んでね。",
                view=SimpleGameSettingView(selected, names[selected]),
                ephemeral=True,
            )


class SettingPanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)
        self.add_item(SettingActionSelect())


# ==================================================
# メンテナンスモード
# ==================================================

class MaintenanceSettingView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=180)

    @discord.ui.button(label="メンテナンス開始", style=discord.ButtonStyle.danger, emoji="🔴")
    async def enable_maintenance(self, interaction, button):
        if not await require_owner(interaction):
            return

        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        settings = get_server_settings(interaction.guild.id)
        settings["maintenance"] = True
        save_server_settings(interaction.guild.id)

        await interaction.response.send_message(
            "メンテナンスモードを **ON** にしたよ。\n一般メンバーはスロットを使えなくなるよ。",
            ephemeral=True,
        )

    @discord.ui.button(label="メンテナンス終了", style=discord.ButtonStyle.success, emoji="🟢")
    async def disable_maintenance(self, interaction, button):
        if not await require_owner(interaction):
            return

        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        settings = get_server_settings(interaction.guild.id)
        settings["maintenance"] = False
        save_server_settings(interaction.guild.id)

        await interaction.response.send_message(
            "メンテナンスモードを **OFF** にしたよ。",
            ephemeral=True,
        )

# Discordログは履歴確認専用。残高復旧処理は完全に削除。

# ==================================================
# /au setting — あう検知設定を1か所に集約
# ==================================================

class AuTimeoutModal(discord.ui.Modal, title="タイムアウト時間の設定"):
    seconds = discord.ui.TextInput(
        label="タイムアウト時間（秒）",
        placeholder="1〜86400（例：5）",
        min_length=1,
        max_length=5,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        try:
            seconds = int(str(self.seconds.value).strip())
        except ValueError:
            await interaction.response.send_message("秒数は数字で入力してね。", ephemeral=True)
            return
        if not 1 <= seconds <= 86400:
            await interaction.response.send_message("1〜86400秒の範囲で指定してね。", ephemeral=True)
            return
        config = get_au_settings(interaction.guild.id)
        config["timeout_seconds"] = seconds
        save_json(AU_SETTINGS_FILE, au_settings)
        await interaction.response.send_message(
            f"✅ あう検知のタイムアウト時間を **{seconds}秒** に設定したよ。",
            ephemeral=True,
        )


class AuChargeLimitModal(discord.ui.Modal, title="1回あたりの請求上限設定"):
    limit = discord.ui.TextInput(
        label="請求上限（万円）",
        placeholder="1〜1000000（例：1000）",
        min_length=1,
        max_length=7,
    )

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        try:
            limit = int(str(self.limit.value).replace(",", "").strip())
        except ValueError:
            await interaction.response.send_message("上限は数字で入力してね。", ephemeral=True)
            return
        if not 1 <= limit <= 1000000:
            await interaction.response.send_message("1〜1000000万円の範囲で指定してね。", ephemeral=True)
            return

        config = get_au_settings(interaction.guild.id)
        config["charge_limit"] = limit
        save_json(AU_SETTINGS_FILE, au_settings)
        await interaction.response.send_message(
            f"✅ あう送信1回あたりの請求上限を **{format_au_charge(limit)}** に設定したよ。",
            ephemeral=True,
        )


class AuTimeoutExemptChannelModal(discord.ui.Modal):
    def __init__(self, action):
        self.action = action
        title = "タイムアウト除外チャンネルを追加" if action == "add" else "タイムアウト除外チャンネルを削除"
        super().__init__(title=title)
        self.channel_id = discord.ui.TextInput(
            label="チャンネルID または #チャンネル",
            placeholder="チャンネルIDを入力",
            min_length=1,
            max_length=25,
        )
        self.add_item(self.channel_id)

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        raw_id = re.sub(r"[^0-9]", "", str(self.channel_id.value).strip())
        if not raw_id:
            await interaction.response.send_message("チャンネルIDかチャンネルメンションを入力してね。", ephemeral=True)
            return
        channel = interaction.guild.get_channel(int(raw_id))
        if channel is None:
            await interaction.response.send_message("このサーバー内にそのチャンネルが見つからないよ。", ephemeral=True)
            return

        config = get_au_settings(interaction.guild.id)
        channels = set(str(x) for x in config.get("timeout_exempt_channels", []))
        if self.action == "add":
            channels.add(raw_id)
            result = f"✅ {channel.mention} をあうタイムアウト対象外にしたよ。"
        else:
            if raw_id not in channels:
                await interaction.response.send_message("そのチャンネルは除外登録されていないよ。", ephemeral=True)
                return
            channels.remove(raw_id)
            result = f"✅ {channel.mention} をタイムアウト対象外から削除したよ。"

        config["timeout_exempt_channels"] = sorted(channels, key=int)
        save_json(AU_SETTINGS_FILE, au_settings)
        await interaction.response.send_message(result, ephemeral=True)


class AuWhitelistModal(discord.ui.Modal):
    def __init__(self, action):
        self.action = action
        title = "ホワイトリストに追加" if action == "add" else "ホワイトリストから削除"
        super().__init__(title=title)
        self.user_id = discord.ui.TextInput(
            label="ユーザーID",
            placeholder="DiscordユーザーIDを入力",
            min_length=17,
            max_length=20,
        )
        self.add_item(self.user_id)

    async def on_submit(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        raw_id = str(self.user_id.value).strip()
        if not raw_id.isdigit():
            await interaction.response.send_message("ユーザーIDは数字で入力してね。", ephemeral=True)
            return

        config = get_au_settings(interaction.guild.id)
        whitelist = set(str(x) for x in config.get("whitelist", []))
        if self.action == "add":
            whitelist.add(raw_id)
            result = f"✅ <@{raw_id}> をこのサーバーのホワイトリストに追加したよ。"
        else:
            if raw_id not in whitelist:
                await interaction.response.send_message("そのユーザーは登録されていないよ。", ephemeral=True)
                return
            whitelist.remove(raw_id)
            result = f"✅ <@{raw_id}> をこのサーバーのホワイトリストから削除したよ。"

        config["whitelist"] = sorted(whitelist, key=int)
        save_json(AU_SETTINGS_FILE, au_settings)
        await interaction.response.send_message(result, ephemeral=True)


class AuPanelButton(discord.ui.Button):
    def __init__(self, label, style, action):
        super().__init__(label=label, style=style)
        self.action = action

    async def callback(self, interaction: discord.Interaction):
        if not await require_owner(interaction):
            return
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return

        config = get_au_settings(interaction.guild.id)
        action = self.action

        if action == "toggle_detection":
            config["enabled"] = not config.get("enabled", True)
            save_json(AU_SETTINGS_FILE, au_settings)
            await interaction.response.edit_message(view=AuSettingPanelView(interaction.guild.id))
        elif action == "toggle_timeout":
            config["timeout_enabled"] = not config.get("timeout_enabled", False)
            save_json(AU_SETTINGS_FILE, au_settings)
            await interaction.response.edit_message(view=AuSettingPanelView(interaction.guild.id))
        elif action == "set_time":
            await interaction.response.send_modal(AuTimeoutModal())
        elif action == "wl_add":
            await interaction.response.send_modal(AuWhitelistModal("add"))
        elif action == "wl_remove":
            await interaction.response.send_modal(AuWhitelistModal("remove"))
        elif action == "wl_list":
            user_ids = sorted(set(str(x) for x in config.get("whitelist", [])), key=int)
            if not user_ids:
                await interaction.response.send_message("このサーバーのホワイトリストは空だよ。", ephemeral=True)
                return
            lines = [f"<@{user_id}>（{user_id}）" for user_id in user_ids[:80]]
            embed = discord.Embed(
                title="📋 あう検知ホワイトリスト",
                description="\n".join(lines),
                color=discord.Color.blurple(),
            )
            embed.set_footer(text=f"登録者数：{len(user_ids)}人")
            await interaction.response.send_message(embed=embed, ephemeral=True)
        elif action == "charge_limit":
            await interaction.response.send_modal(AuChargeLimitModal())
        elif action == "toggle_extremes":
            config["show_charge_extremes"] = not config.get("show_charge_extremes", False)
            save_json(AU_SETTINGS_FILE, au_settings)
            await interaction.response.edit_message(view=AuSettingPanelView(interaction.guild.id))
        elif action == "reset_extremes":
            config["charge_min"] = None
            config["charge_max"] = None
            save_json(AU_SETTINGS_FILE, au_settings)
            await interaction.response.edit_message(view=AuSettingPanelView(interaction.guild.id))
        elif action == "exempt_add":
            await interaction.response.send_modal(AuTimeoutExemptChannelModal("add"))
        elif action == "exempt_remove":
            await interaction.response.send_modal(AuTimeoutExemptChannelModal("remove"))
        elif action == "exempt_list":
            channel_ids = config.get("timeout_exempt_channels", [])
            if not channel_ids:
                await interaction.response.send_message("タイムアウト対象外チャンネルはまだ登録されていないよ。", ephemeral=True)
                return
            lines = []
            for channel_id in channel_ids[:80]:
                channel = interaction.guild.get_channel(int(channel_id))
                lines.append(channel.mention if channel else f"チャンネルID: {channel_id}（見つからない）")
            embed = discord.Embed(
                title="⏱️ あうタイムアウト対象外チャンネル",
                description="\n".join(lines),
                color=discord.Color.blurple(),
            )
            embed.set_footer(text=f"登録数：{len(channel_ids)}チャンネル")
            await interaction.response.send_message(embed=embed, ephemeral=True)


class AuSettingPanelView(discord.ui.LayoutView):
    def __init__(self, guild_id: int):
        super().__init__(timeout=300)

        config = get_au_settings(guild_id)
        timeout_text = (
            f"ON（{config.get('timeout_seconds', 60)}秒）"
            if config.get("timeout_enabled", False)
            else "OFF"
        )
        detection_text = "ON" if config.get("enabled", True) else "OFF"
        whitelist_count = len(set(str(x) for x in config.get("whitelist", [])))
        charge_limit = format_au_charge(config.get("charge_limit", 1000))
        min_charge = config.get("charge_min")
        max_charge = config.get("charge_max")
        extremes_text = (
            f"最高：{format_au_charge(max_charge)} / 最低：{format_au_charge(min_charge)}"
            if min_charge is not None and max_charge is not None
            else "まだ記録なし"
        )
        exempt_count = len(config.get("timeout_exempt_channels", []))

        container = discord.ui.Container(
            discord.ui.TextDisplay(
                "# 🛡️ au-spam 設定\n"
                "自動請求・タイムアウト等の設定を管理します。"
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "### 🤖 自動タイムアウト\n"
                f"検知：**{detection_text}** ／ 状態：**{timeout_text}**"
            ),
            discord.ui.ActionRow(
                AuPanelButton("検知 ON / OFF", discord.ButtonStyle.primary, "toggle_detection"),
                AuPanelButton("タイムアウト ON / OFF", discord.ButtonStyle.danger, "toggle_timeout"),
                AuPanelButton("時間を設定", discord.ButtonStyle.secondary, "set_time"),
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "### 👥 ホワイトリスト\n"
                f"登録数：**{whitelist_count}人**"
            ),
            discord.ui.ActionRow(
                AuPanelButton("WL追加", discord.ButtonStyle.success, "wl_add"),
                AuPanelButton("WL削除", discord.ButtonStyle.secondary, "wl_remove"),
                AuPanelButton("WL一覧", discord.ButtonStyle.secondary, "wl_list"),
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "### 📈 請求上限\n"
                f"1回あたりの請求上限：**{charge_limit}**"
            ),
            discord.ui.ActionRow(
                AuPanelButton("請求上限を設定", discord.ButtonStyle.primary, "charge_limit"),
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "### 💰 請求額の範囲\n"
                f"表示：**{'ON' if config.get('show_charge_extremes', False) else 'OFF'}**\n"
                f"{extremes_text}"
            ),
            discord.ui.ActionRow(
                AuPanelButton("最高・最低表示 ON / OFF", discord.ButtonStyle.primary, "toggle_extremes"),
                AuPanelButton("最高・最低リセット", discord.ButtonStyle.danger, "reset_extremes"),
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "### 🎯 タイムアウト対象外チャンネル\n"
                f"登録数：**{exempt_count}チャンネル**"
            ),
            discord.ui.ActionRow(
                AuPanelButton("除外CH追加", discord.ButtonStyle.success, "exempt_add"),
                AuPanelButton("除外CH削除", discord.ButtonStyle.secondary, "exempt_remove"),
                AuPanelButton("除外CH一覧", discord.ButtonStyle.secondary, "exempt_list"),
            ),
            discord.ui.Separator(),
            discord.ui.TextDisplay(
                "### 🕒 タイムアウト仕様\n"
                "1〜86400秒で指定可能。Discord側は1時間に設定し、指定時間後に自動解除するよ。"
            ),
            accent_color=discord.Color.blurple(),
        )
        self.add_item(container)


au_group = app_commands.Group(name="au", description="あう検知の設定")


@au_group.command(name="debt", description="請求額・支払い済み・未払いの集計を確認")
@app_commands.describe(member="個人別の集計を確認するメンバー（省略するとサーバー全体）")
async def au_debt_command(
    interaction: discord.Interaction,
    member: discord.Member | None = None,
):
    if not await require_owner(interaction):
        return
    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    if member is not None:
        record = get_au_debt_record(interaction.guild.id, member.id)
        embed = discord.Embed(
            title="📊 あう請求・支払い集計",
            description=f"対象：{member.mention}",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="請求された額（累計）", value=f"**{format_au_charge(record['billed'])}**", inline=True)
        embed.add_field(name="支払った額（累計）", value=f"**{format_au_charge(record['paid'])}**", inline=True)
        embed.add_field(name="未払い額", value=f"**{format_au_charge(record['unpaid'])}**", inline=True)
        embed.add_field(name="請求回数", value=f"{record['bill_count']}回", inline=True)
    else:
        totals = get_au_guild_debt_totals(interaction.guild.id)
        embed = discord.Embed(
            title="📊 サーバー全体のあう請求・支払い集計",
            color=discord.Color.blurple(),
        )
        embed.add_field(name="請求された額（累計）", value=f"**{format_au_charge(totals['billed'])}**", inline=True)
        embed.add_field(name="支払った額（累計）", value=f"**{format_au_charge(totals['paid'])}**", inline=True)
        embed.add_field(name="未払い額", value=f"**{format_au_charge(totals['unpaid'])}**", inline=True)
        embed.add_field(name="請求回数", value=f"{totals['bill_count']}回", inline=True)
        embed.add_field(name="集計対象", value=f"{len(au_debt_records.get(str(interaction.guild.id), {}))}人", inline=True)

    embed.set_footer(text="支払いボタンの記録を集計。Bot内の残高・現金は変更しません。")
    await interaction.response.send_message(embed=embed, ephemeral=True)



# ==================================================
# 借金ランキング（現在額・累計額）
# ==================================================

def get_au_debt_ranking_rows(guild_id, ranking_type):
    """サーバー内の借金記録からランキングを作る。"""
    guild_data = au_debt_records.get(str(guild_id), {})
    field = "unpaid" if ranking_type == "current" else "billed"
    rows = []

    for user_id, record in guild_data.items():
        if not isinstance(record, dict):
            continue
        try:
            amount = max(0, int(record.get(field, 0)))
        except (TypeError, ValueError):
            amount = 0

        # 現在額は未払い0円を除外。累計は請求履歴がある人だけ表示。
        if amount > 0:
            rows.append((str(user_id), amount))

    rows.sort(key=lambda item: (-item[1], int(item[0]) if item[0].isdigit() else 0))
    return rows


class AuDebtRankingView(discord.ui.View):
    def __init__(self, ctx, ranking_type, rows):
        super().__init__(timeout=180)
        self.ctx = ctx
        self.ranking_type = ranking_type
        self.rows = rows
        self.page = 0
        self.per_page = 10
        self.message = None
        self.update_buttons()

    @property
    def max_page(self):
        return max(0, (len(self.rows) - 1) // self.per_page)

    def update_buttons(self):
        self.previous_button.disabled = self.page <= 0
        self.next_button.disabled = self.page >= self.max_page

    def make_embed(self):
        is_current = self.ranking_type == "current"
        title = "💸 現在の借金ランキング" if is_current else "🏆 累計借金ランキング"
        field = "unpaid" if is_current else "billed"
        start = self.page * self.per_page
        page_rows = self.rows[start:start + self.per_page]

        if page_rows:
            lines = []
            for index, (user_id, amount) in enumerate(page_rows, start=start + 1):
                medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(index, f"**{index}.**")
                lines.append(f"{medal} <@{user_id}> — **{format_au_charge(amount)}**")
            description = "\n".join(lines)
        else:
            description = "ランキング対象者はいないよ。"

        embed = discord.Embed(
            title=title,
            description=description,
            color=discord.Color.gold() if is_current else discord.Color.blurple(),
        )
        embed.set_footer(
            text=f"対象：このサーバーのみ / {self.page + 1}ページ目・全{self.max_page + 1}ページ"
        )
        return embed

    async def interaction_check(self, interaction: discord.Interaction):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message(
                "このランキングのページ操作は、表示した本人だけが使えるよ。",
                ephemeral=True,
            )
            return False
        return True

    @discord.ui.button(label="前へ", emoji="◀️", style=discord.ButtonStyle.secondary)
    async def previous_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = max(0, self.page - 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    @discord.ui.button(label="次へ", emoji="▶️", style=discord.ButtonStyle.secondary)
    async def next_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.page = min(self.max_page, self.page + 1)
        self.update_buttons()
        await interaction.response.edit_message(embed=self.make_embed(), view=self)

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass


async def send_au_debt_ranking(ctx, ranking_type):
    if ctx.guild is None:
        await ctx.send("このコマンドはサーバー内で使ってね。")
        return

    rows = get_au_debt_ranking_rows(ctx.guild.id, ranking_type)
    view = AuDebtRankingView(ctx, ranking_type, rows)
    view.message = await ctx.send(embed=view.make_embed(), view=view)


@bot.command(name="debtランキング", aliases=["debt_rank", "借金ランキング"])
async def au_current_debt_ranking_command(ctx: commands.Context):
    """現在の未払い借金ランキングを表示する。"""
    await send_au_debt_ranking(ctx, "current")


@bot.command(name="debt累計ランキング", aliases=["debt_totalランキング", "累計借金ランキング"])
async def au_total_debt_ranking_command(ctx: commands.Context):
    """累計請求額ランキングを表示する。"""
    await send_au_debt_ranking(ctx, "total")


@bot.command(name="debt自分", aliases=["debt_me", "自分の借金"])
async def au_my_debt_command(ctx: commands.Context):
    """自分の請求額・支払い済み・未払い額を表示する。"""
    if ctx.guild is None:
        await ctx.send("このコマンドはサーバー内で使ってね。")
        return

    record = au_debt_records.get(str(ctx.guild.id), {}).get(str(ctx.author.id), {})
    def safe_amount(key):
        try:
            return max(0, int(record.get(key, 0)))
        except (TypeError, ValueError, AttributeError):
            return 0

    embed = discord.Embed(
        title="📊 自分の借金状況",
        description=f"対象：{ctx.author.mention}",
        color=discord.Color.blurple(),
    )
    embed.add_field(name="現在の未払い額", value=f"**{format_au_charge(safe_amount('unpaid'))}**", inline=True)
    embed.add_field(name="請求された額（累計）", value=f"**{format_au_charge(safe_amount('billed'))}**", inline=True)
    embed.add_field(name="支払った額（累計）", value=f"**{format_au_charge(safe_amount('paid'))}**", inline=True)
    embed.add_field(name="請求回数", value=f"{safe_amount('bill_count')}回", inline=True)
    await ctx.send(embed=embed)


@au_group.command(name="setting", description="あう検知・タイムアウト・ホワイトリスト・請求上限を設定")
async def au_setting_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    await interaction.response.send_message(
        view=AuSettingPanelView(interaction.guild.id),
        ephemeral=True,
    )

bot.tree.add_command(au_group)


# ==================================================
# /setting
# ==================================================

@bot.tree.command(name="setting", description="Botの設定パネルを開く（オーナー本人専用）")
async def setting_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    settings = get_server_settings(interaction.guild.id)
    bet_limits = settings.get("bet_limits", {})

    def format_limit(game_key):
        limits = bet_limits.get(game_key, {})
        min_v = limits.get("min", 0)
        max_v = limits.get("max", "inf")
        max_str = "無制限" if max_v == "inf" else money(max_v)
        return f"最低: {money(min_v)} / 最高: {max_str}"

    embed = discord.Embed(
        title="Bot設定パネル",
        description="下のメニューから変更したい設定を選んでね。",
        color=discord.Color.blurple(),
    )

    embed.add_field(name="🎰 スロット賭け金", value=format_limit("slot"), inline=True)
    embed.add_field(name="🌝 COLOR賭け金", value=format_limit("color"), inline=True)
    embed.add_field(
        name="🃏 HL",
        value=f"{format_limit('hl')}\n表示：{'写真' if settings.get('hl_card_mode', 'photo') == 'photo' else '絵文字'}",
        inline=True,
    )
    embed.add_field(
        name="♠️ BJ",
        value=f"{format_limit('bj')}\n表示：{'写真' if settings.get('bj_card_mode', 'emoji') == 'photo' else '絵文字'}",
        inline=True,
    )
    embed.add_field(name="メンテナンス", value="ON" if settings.get("maintenance", False) else "OFF", inline=True)
    embed.add_field(name="💣 MINE", value=f"盤面：{', '.join(str(x) + '×' + str(x) for x in settings.get('mine_sizes', [3, 4]))}\n基本配当係数：{settings.get('mine_base_multiplier', 0.85)}", inline=True)
    embed.add_field(name="⛏️ TH", value=f"石：{settings.get('th_rock_chance', 50)}% / ダイヤ：{settings.get('th_diamond_chance', 70)}% / 宝箱：{settings.get('th_chest_chance', 25)}%", inline=True)
    embed.add_field(name="絵柄・出現比率", value=get_weights_text(settings["weights"]), inline=False)

    await interaction.response.send_message(embed=embed, view=SettingPanelView(), ephemeral=True)


# ==================================================
# 無料スコア追加パネル（全ユーザー利用可・ゲーム内スコア専用）
# ==================================================

class FreeScoreModal(discord.ui.Modal, title="無料スコアを追加"):
    amount = discord.ui.TextInput(
        label="追加するゲーム内スコア",
        placeholder="例：1000（1〜1,000,000）",
        min_length=1,
        max_length=7,
        required=True,
    )

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.amount.value).replace(",", "").strip()
        if not raw.isdigit():
            await interaction.response.send_message("1〜1,000,000の整数を入力してね。", ephemeral=True)
            return
        amount = int(raw)
        if amount < 1 or amount > 1_000_000:
            await interaction.response.send_message("追加できるのは1〜1,000,000スコアだよ。", ephemeral=True)
            return

        try:
            before = get_score(interaction.user.id)
            after = before + amount
            set_score(interaction.user.id, after)
            record_coin({
                "type": "free_score_claim",
                "timestamp": datetime.now(timezone.utc).timestamp(),
                "guild_id": interaction.guild.id if interaction.guild else None,
                "user_id": str(interaction.user.id),
                "username": str(interaction.user),
                "actor_id": str(interaction.user.id),
                "amount": amount,
                "before": before,
                "after": after,
                "source": "discord_free_score_panel",
            })
        except Exception:
            traceback.print_exc()
            await interaction.response.send_message(
                "残高の更新に失敗したよ。時間をおいてもう一度試してね。",
                ephemeral=True,
            )
            return

        embed = discord.Embed(
            title="✅ 無料スコア追加完了",
            description=(
                f"追加スコア：**{money(amount)}**\n"
                f"追加前：**{money(before)}**\n"
                f"現在の残高：**{money(after)}**\n\n"
                "ゲーム内スコアのみの更新です。実際の入金・決済はありません。"
            ),
            color=discord.Color.green(),
        )
        await interaction.response.send_message(embed=embed, ephemeral=True)

        if interaction.guild is not None:
            await send_coin_log(
                interaction.guild,
                discord.Embed(
                    title="🪙 無料スコア追加ログ",
                    description=(
                        f"ユーザー：{interaction.user.mention} (`{interaction.user.id}`)\n"
                        f"追加額：**{money(amount)}**\n"
                        f"変更前：**{money(before)}**\n"
                        f"変更後：**{money(after)}**\n"
                        "方式：Discord無料スコアパネル"
                    ),
                    color=discord.Color.blurple(),
                ),
            )


class FreeScorePanelView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="無料スコアを追加",
        style=discord.ButtonStyle.success,
        emoji="🪙",
        custom_id="mbot:free_score:add",
    )
    async def add_score(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(FreeScoreModal())


@bot.tree.command(
    name="score-panel",
    description="無料ゲーム内スコア追加パネルを設置する",
)
async def free_score_panel_command(interaction: discord.Interaction):
    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    embed = discord.Embed(
        title="🪙 無料スコアチャージ",
        description=(
            "ボタンから好きな数量のゲーム内スコアを追加できます。\n\n"
            "**追加上限：1回 1,000,000スコア**\n"
            "全メンバー利用可能・回数制限なし\n\n"
            "※これはゲーム内スコア専用の機能です。現金・เงินจริง・実際の入金や決済は一切扱いません。"
        ),
        color=discord.Color.gold(),
    )
    embed.set_footer(text="MBOT WEB • FREE IN-GAME SCORE")
    await interaction.response.send_message(embed=embed, view=FreeScorePanelView())


# ==================================================
# /coinrecovery
# ==================================================

@bot.tree.command(
    name="coinrecovery",
    description="廃止済み。残高はTursoを正本として管理します。",
)
async def coinrecovery_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return
    await interaction.response.send_message(
        "このコマンドによる残高復旧は廃止しました。\n"
        "Discordログはゲーム履歴の確認専用で、残高の復元・変更には使用しません。\n"
        "現在の残高はTursoに保存された値だけを使用します。",
        ephemeral=True,
    )

# ==================================================
# /settinginfo 設定の確認
# ==================================================

@bot.tree.command(name="settinginfo", description="現在のBot設定を表示する")
async def setting_info_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    if interaction.guild is None:
        await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
        return

    settings = get_server_settings(interaction.guild.id)

    permission_labels = {
        "everyone": "全メンバー",
        "owner": "ownerロール以上",
        "admin": "管理者のみ",
    }

    embed = discord.Embed(title="現在の設定", color=discord.Color.blurple())
    embed.add_field(name="最低賭け金", value=money(int(settings["min_bet"])), inline=True)
    embed.add_field(
        name="使用権限",
        value=permission_labels.get(settings.get("slot_permission", "everyone"), "全メンバー"),
        inline=True,
    )
    embed.add_field(name="メンテナンス", value="ON" if settings.get("maintenance") else "OFF", inline=True)
    embed.add_field(name="出目の絵文字タイプ", value=get_display_mode_name(settings), inline=True)
    embed.add_field(name="絵柄ごとの比率", value=get_weights_text(settings["weights"]), inline=False)
    embed.add_field(name="固定ログ送信先", value=f"<#{LOG_CHANNEL_ID}>", inline=False)

    await interaction.response.send_message(embed=embed, ephemeral=True)

# ==================================================
# Flask（Mbot Web / Discord OAuth / score表示）
# ==================================================

WEB_SCORE_LOCK = RLock()

# 直近5分以内にアクセスがあったブラウザーセッションをオンラインとして数える。
WEB_PRESENCE_LOCK = RLock()
WEB_PRESENCE_SESSIONS = {}
WEB_PRESENCE_WINDOW_SECONDS = 300


def web_update_presence():
    user = session.get('user')
    if not (isinstance(user, dict) and user.get('id')):
        return web_count_online_users()
    presence_id = 'discord:' + str(user['id'])
    now = datetime.now(timezone.utc).timestamp()
    cutoff = now - WEB_PRESENCE_WINDOW_SECONDS
    with WEB_PRESENCE_LOCK:
        expired = [key for key, record in WEB_PRESENCE_SESSIONS.items() if (record.get('seen_at', 0) if isinstance(record, dict) else record) < cutoff]
        for key in expired: WEB_PRESENCE_SESSIONS.pop(key, None)
        WEB_PRESENCE_SESSIONS[presence_id] = {'seen_at': now, 'display_name': str(user.get('display_name') or user.get('username') or 'Discord User'), 'username': str(user.get('username') or ''), 'avatar': user.get('avatar'), 'authenticated': True}
    if TURSO_DATABASE_URL:
        try:
            visit_session_id = session.get('web_visit_session_id')
            if not visit_session_id:
                visit_session_id = secrets.token_urlsafe(24)
                session['web_visit_session_id'] = visit_session_id
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute('''CREATE TABLE IF NOT EXISTS web_visit_sessions (session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, username TEXT, display_name TEXT NOT NULL, avatar TEXT, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
                    cursor.execute('''INSERT INTO web_visit_sessions (session_id,user_id,username,display_name,avatar) VALUES (?,?,?,?,?) ON CONFLICT (session_id) DO UPDATE SET username=EXCLUDED.username, display_name=EXCLUDED.display_name, avatar=EXCLUDED.avatar, last_seen=CURRENT_TIMESTAMP''', (visit_session_id, str(user['id']), user.get('username'), user.get('display_name') or user.get('username') or 'Discord User', user.get('avatar')))
                connection.commit()
        except Exception:
            app.logger.exception('Could not record Discord visitor history')
    return web_count_online_users()

def web_count_online_users():
    cutoff = datetime.now(timezone.utc).timestamp() - WEB_PRESENCE_WINDOW_SECONDS
    with WEB_PRESENCE_LOCK:
        expired = [key for key, record in WEB_PRESENCE_SESSIONS.items() if (record.get('seen_at', 0) if isinstance(record, dict) else record) < cutoff]
        for key in expired: WEB_PRESENCE_SESSIONS.pop(key, None)
        return sum(1 for record in WEB_PRESENCE_SESSIONS.values() if isinstance(record, dict) and record.get('authenticated'))


app = Flask(__name__)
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
SCORE_DATA_KEY = os.environ.get("BALANCE_DATA_KEY", "balances.json")

WEB_DIR = Path(__file__).resolve().parent / "web"

def extract_web_archives():
    """Restore bundled web assets before Flask starts serving requests."""
    from zipfile import ZipFile
    import shutil

    WEB_DIR.mkdir(parents=True, exist_ok=True)
    for archive_name in ("all-game-icons.zip", "games.zip", "sounds.zip"):
        archive_path = WEB_DIR / archive_name
        if not archive_path.is_file():
            continue
        with ZipFile(archive_path) as archive:
            base = WEB_DIR.resolve()
            for member in archive.infolist():
                target = (WEB_DIR / member.filename).resolve()
                if target != base and base not in target.parents:
                    raise RuntimeError(f"Unsafe path in {archive_name}: {member.filename}")
            archive.extractall(WEB_DIR)

    # Legacy repository-wide image bundle stores paths relative to repo root.
    root_image_archive = WEB_DIR.parent / "images.zip"
    if root_image_archive.is_file():
        with ZipFile(root_image_archive) as archive:
            base = WEB_DIR.parent.resolve()
            for member in archive.infolist():
                target = (WEB_DIR.parent / member.filename).resolve()
                if target != base and base not in target.parents:
                    raise RuntimeError(f"Unsafe path in images.zip: {member.filename}")
            archive.extractall(WEB_DIR.parent)

extract_web_archives()
WEB_OWNER_DISCORD_ID = str(OWNER_USER_ID)


@app.route("/es-assets/<path:filename>")
def web_es_asset(filename):
    # ES reel sprite sheet is stored under web/es-assets/ and must be served by the main.py Flask app.
    return send_from_directory(str(WEB_DIR / "es-assets"), filename)


@app.route("/assets/<path:filename>")
def web_public_asset(filename):
    # Public game artwork (including Cheese Slot symbols) lives under web/assets/.
    return send_from_directory(str(WEB_DIR / "assets"), filename, conditional=True, max_age=3600)


@app.after_request
def web_inject_shared_header(response):
    # This is the actual Flask app launched by Railway (main.py).
    if (response.mimetype == "text/html"
            and request.path not in ("/", "/login", "/callback", "/cheeseslot", "/cheeseslot.html")
            and not request.path.startswith(("/api/", "/logout"))
            and response.status_code == 200):
        try:
            response.direct_passthrough = False
            html = response.get_data(as_text=True)
            if "</head>" in html and "global-header.js" not in html:
                assets = '<link rel="stylesheet" href="/global-header.css?v=3"><script defer src="/global-header.js?v=3"></script>'
                html = html.replace("</head>", assets + "</head>", 1)
                response.set_data(html)
        except Exception:
            app.logger.exception("Shared MBOT header injection failed")
    return response


@app.route("/global-header.js")
def web_global_header_js():
    return send_from_directory(str(WEB_DIR), "global-header.js", mimetype="application/javascript")


@app.route("/global-header.css")
def web_global_header_css():
    return send_from_directory(str(WEB_DIR), "global-header.css", mimetype="text/css")

# WebはDiscordログイン済みユーザーが利用可能。管理者専用操作は各API/コマンド側で個別に認可する。
@app.before_request
def web_owner_only_gate():
    allowed_endpoints = {"web_login", "web_callback", "health", "web_api_me"}
    if request.endpoint in allowed_endpoints or request.endpoint == "static":
        return None
    # The lobby must remain viewable by guests. API requests must reach their
    # own handlers so they can return JSON 401/403 responses instead of an
    # HTML Discord-login redirect that breaks game clients.
    if (request.path == "/" or request.path.startswith(("/api/", "/static/", "/es-assets/"))
            or request.path == "/favicon.ico"):
        return None
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return redirect("/login")
    return None

 
VIDEOSLOT_ASSET_KEYS = (
    "scene_bg.webp",
    "scene_character.webp",
    "scene_bowl_4.webp",
    "scene_bowl_5.webp",
    "scene_bowl_6.webp",
    "scene_bowl_7.webp",
    "scene_bowl_8.webp",
    "scene_background.mp4",
)

# Turso内の既存キー（.webp）を維持しつつ、PNG実データに合わせてWeb公開URLは.pngに統一する。
VIDEOSLOT_ASSET_ALIASES = {
    "scene_bg.png": "scene_bg.webp",
    "scene_character.png": "scene_character.webp",
    "scene_bowl_4.png": "scene_bowl_4.webp",
    "scene_bowl_5.png": "scene_bowl_5.webp",
    "scene_bowl_6.png": "scene_bowl_6.webp",
    "scene_bowl_7.png": "scene_bowl_7.webp",
    "scene_bowl_8.png": "scene_bowl_8.webp",
}

@app_commands.command(name="videoslot_assets", description="動画スロット演出用の画像7枚をTursoへ保存（Botオーナー専用）")
@app_commands.describe(
    background="1枚目：背景画像",
    character="2枚目：左側の人物画像",
    bowl_stage4="3枚目：丼の初期状態",
    bowl_stage5="4枚目：丼の1段階減",
    bowl_stage6="5枚目：丼の2段階減",
    bowl_stage7="6枚目：丼の3段階減",
    bowl_stage8="7枚目：丼の4段階減（空）",
)
async def upload_videoslot_assets(
    interaction: discord.Interaction,
    background: discord.Attachment,
    character: discord.Attachment,
    bowl_stage4: discord.Attachment,
    bowl_stage5: discord.Attachment,
    bowl_stage6: discord.Attachment,
    bowl_stage7: discord.Attachment,
    bowl_stage8: discord.Attachment,
):
    """Bot owner only: save seven video-slot scene images to Turso."""
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message("このコマンドはBotオーナー専用です。", ephemeral=True)
        return
    attachments = [background, character, bowl_stage4, bowl_stage5, bowl_stage6, bowl_stage7, bowl_stage8]
    if not TURSO_DATABASE_URL:
        await interaction.response.send_message("TURSO_DATABASE_URLが設定されていないためTursoへ保存できません。", ephemeral=True)
        return
    if any(not (a.content_type or "").startswith("image/") for a in attachments):
        await interaction.response.send_message("7項目すべて画像ファイルを指定してください。", ephemeral=True)
        return
    if any(a.size > 8 * 1024 * 1024 for a in attachments):
        await interaction.response.send_message("画像1枚あたり8MB以下にしてください。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        payloads = []
        for key, attachment in zip(VIDEOSLOT_ASSET_KEYS, attachments):
            data = await attachment.read()
            # Discordの申告MIMEより実データのシグネチャを優先する。
            if data.startswith(b"\x89PNG\r\n\x1a\n"):
                content_type = "image/png"
            elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
                content_type = "image/webp"
            elif data.startswith(b"\xff\xd8\xff"):
                content_type = "image/jpeg"
            elif data.startswith((b"GIF87a", b"GIF89a")):
                content_type = "image/gif"
            else:
                content_type = attachment.content_type or "application/octet-stream"
            payloads.append((key, content_type, data))

        def save_assets():
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS web_videoslot_assets (
                            asset_key TEXT PRIMARY KEY,
                            content_type TEXT NOT NULL,
                            asset_data BYTEA NOT NULL,
                            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    for key, content_type, data in payloads:
                        cursor.execute("""
                            INSERT INTO web_videoslot_assets (asset_key, content_type, asset_data, updated_at)
                            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                            ON CONFLICT (asset_key) DO UPDATE SET
                                content_type=EXCLUDED.content_type,
                                asset_data=EXCLUDED.asset_data,
                                updated_at=CURRENT_TIMESTAMP
                        """, (key, content_type, data))
        await asyncio.to_thread(save_assets)
        await interaction.followup.send("✅ 画像7枚をTursoに保存したよ。Web側で読み込める状態になりました。", ephemeral=True)
    except Exception as error:
        print(f"[VIDEOSLOT ASSET UPLOAD ERROR] {error}")
        await interaction.followup.send("❌ Tursoへの保存に失敗しました。Renderログを確認してください。", ephemeral=True)


bot.tree.add_command(upload_videoslot_assets)

@app_commands.command(name="videoslot_video", description="VIDEO SLOTの背景動画をTursoへ保存（Botオーナー専用）")
@app_commands.describe(
    video="背景に流すMP4動画（直接添付する場合）",
    video_url="Discordに投稿したMP4動画のリンク（添付できない場合）",
)
async def upload_videoslot_video(
    interaction: discord.Interaction,
    video: discord.Attachment = None,
    video_url: str = None,
):
    if not await bot.is_owner(interaction.user):
        await interaction.response.send_message("このコマンドはBotオーナー専用です。", ephemeral=True)
        return
    if not TURSO_DATABASE_URL:
        await interaction.response.send_message("TURSO_DATABASE_URLが設定されていないためTursoへ保存できません。", ephemeral=True)
        return
    if (video is None) == (not video_url):
        await interaction.response.send_message("MP4を添付するか、video_urlにDiscord動画リンクを指定してください。どちらか一方です。", ephemeral=True)
        return

    max_video_size = 20 * 1024 * 1024
    if video is not None:
        content_type = (video.content_type or "").lower().split(";")[0].strip()
        if content_type != "video/mp4" and not video.filename.lower().endswith(".mp4"):
            await interaction.response.send_message("MP4動画を指定してください。", ephemeral=True)
            return
        if video.size > max_video_size:
            await interaction.response.send_message("動画は20MB以下にしてください。", ephemeral=True)
            return
    else:
        parsed = urlparse(video_url.strip())
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"cdn.discordapp.com", "media.discordapp.net"}
            or not parsed.path.startswith("/attachments/")
            or not parsed.path.lower().endswith(".mp4")
        ):
            await interaction.response.send_message("Discordの添付動画リンク（cdn.discordapp.com または media.discordapp.net の .mp4）を指定してください。", ephemeral=True)
            return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        if video is not None:
            data = await video.read()
        else:
            def download_video():
                req = Request(video_url.strip(), headers={"User-Agent": "Mbot-VideoSlot/1.0"})
                with urlopen(req, timeout=20) as response:
                    final_url = urlparse(response.geturl())
                    if final_url.scheme != "https" or final_url.hostname not in {"cdn.discordapp.com", "media.discordapp.net"}:
                        raise ValueError("unexpected download host")
                    length = response.headers.get("Content-Length")
                    if length and int(length) > max_video_size:
                        raise ValueError("video exceeds 20MB")
                    payload = response.read(max_video_size + 1)
                    if len(payload) > max_video_size:
                        raise ValueError("video exceeds 20MB")
                    return payload
            data = await asyncio.to_thread(download_video)

        if not data:
            raise ValueError("empty video")
        if len(data) > max_video_size:
            raise ValueError("video exceeds 20MB")
        if len(data) < 12 or data[4:8] != b"ftyp":
            raise ValueError("file is not a valid MP4")
        def save_video():
            with connect() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS web_videoslot_assets (
                            asset_key TEXT PRIMARY KEY,
                            content_type TEXT NOT NULL,
                            asset_data BYTEA NOT NULL,
                            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    cursor.execute("""
                        INSERT INTO web_videoslot_assets (asset_key, content_type, asset_data, updated_at)
                        VALUES (?, 'video/mp4', ?, CURRENT_TIMESTAMP)
                        ON CONFLICT (asset_key) DO UPDATE SET
                            content_type=EXCLUDED.content_type,
                            asset_data=EXCLUDED.asset_data,
                            updated_at=CURRENT_TIMESTAMP
                    """, ("scene_background.mp4", data))
        await asyncio.to_thread(save_video)
        await interaction.followup.send("✅ 背景動画をTursoに保存しました。/videoslotでループ再生します。", ephemeral=True)
    except Exception as error:
        print(f"[VIDEOSLOT VIDEO UPLOAD ERROR] {error}")
        message = "動画のTurso保存に失敗しました。"
        if "20MB" in str(error):
            message = "動画は20MB以下にしてください。"
        elif "valid MP4" in str(error):
            message = "有効なMP4動画ではありません。"
        await interaction.followup.send(f"❌ {message} Renderログを確認してください。", ephemeral=True)

bot.tree.add_command(upload_videoslot_video)


def web_is_owner(user):
    return isinstance(user, dict) and str(user.get("id", "")) == WEB_OWNER_DISCORD_ID


def web_get_setting(setting_key, default_message):
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is not configured")
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_site_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("SELECT setting_value FROM web_site_settings WHERE setting_key = ?", (setting_key,))
            row = cursor.fetchone()
    if not row:
        return {"enabled": False, "message": default_message}
    value = row[0]
    if isinstance(value, str):
        value = json.loads(value)
    return {
        "enabled": bool(value.get("enabled", False)) if isinstance(value, dict) else False,
        "message": str(value.get("message") or default_message),
    }


def web_set_setting(setting_key, enabled, message):
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is not configured")
    payload = json.dumps({"enabled": bool(enabled), "message": str(message)})
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_site_settings (
                    setting_key TEXT PRIMARY KEY,
                    setting_value TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute("""
                INSERT INTO web_site_settings (setting_key, setting_value, updated_at)
                VALUES (?, ?, CURRENT_TIMESTAMP)
                ON CONFLICT (setting_key) DO UPDATE
                SET setting_value = EXCLUDED.setting_value, updated_at = CURRENT_TIMESTAMP
            """, (setting_key, payload))


def web_get_maintenance_state():
    return web_get_setting("maintenance_mode", "The games are temporarily unavailable for maintenance.")


def web_set_maintenance_state(enabled, message):
    web_set_setting("maintenance_mode", enabled, message)


WEB_MAINTENANCE_GAMES = (
    "plinko", "roulette", "poker", "blackjack", "highlow", "coinflip",
    "treasurehunt", "excavation", "chicken", "crash", "royaljewelblast",
    "crazytime", "videoslot", "th",
)


def web_get_game_maintenance(game):
    if game not in WEB_MAINTENANCE_GAMES:
        raise ValueError("Unknown game")
    return web_get_setting(f"maintenance_{game}", f"{game.title()} is temporarily under maintenance.")


def web_set_game_maintenance(game, enabled, message):
    if game not in WEB_MAINTENANCE_GAMES:
        raise ValueError("Unknown game")
    web_set_setting(f"maintenance_{game}", enabled, message)


# Web上のゲームページ・ゲームAPIはDiscord OAuth連携必須。
# メンテナンス設定はページだけでなく、ゲームAPIにも適用して直接アクセスを防ぐ。
@app.before_request
def require_discord_link_for_web_games():
    path = request.path.rstrip('/') or '/'
    is_game_page = path in {'/plinko', '/roulette', '/poker', '/poker.html', '/videoslot', '/videoslot.html', '/blackjack', '/highlow', '/th'} or path.startswith('/games/')
    is_game_api = path.startswith('/api/plinko/') or path.startswith('/api/roulette/') or path.startswith('/api/poker/') or path.startswith('/api/videoslot/') or path.startswith('/api/blackjack/') or path.startswith('/api/highlow/') or path.startswith('/api/th/') or path.startswith('/api/games/')
    if not (is_game_page or is_game_api):
        return None
    user = session.get('user')
    if not isinstance(user, dict) or not user.get('id'):
        if is_game_api:
            return jsonify({'error': 'login_required', 'message': 'Discord login required.'}), 401
        return redirect('/login')
    # オーナーはメンテナンス中も動作確認できる。一般ユーザーには通常どおり停止を適用。
    if web_is_owner(user):
        return None
    try:
        maintenance = web_get_maintenance_state()
        if maintenance["enabled"]:
            if is_game_api:
                return jsonify({"error": "maintenance_mode", "message": maintenance["message"]}), 503
            return redirect("/maintenance")
        game = "plinko" if path.startswith("/plinko") or path.startswith("/api/plinko/") else (
            "roulette" if path.startswith("/roulette") or path.startswith("/api/roulette/") else (
                "poker" if path.startswith("/poker") or path.startswith("/api/poker/") else (
                    "videoslot" if path.startswith("/videoslot") or path.startswith("/api/videoslot/") else (
                        "blackjack" if path.startswith("/blackjack") or path.startswith("/api/blackjack/") else (
                            "highlow" if path.startswith("/highlow") or path.startswith("/api/highlow/") else ("th" if path == "/th" or path.startswith("/api/th/") else None)
                        )
                    )
                )
            )
        )
        if game:
            game_state = web_get_game_maintenance(game)
            if game_state["enabled"]:
                if is_game_api:
                    return jsonify({"error": f"{game}_maintenance", "message": game_state["message"]}), 503
                return redirect(f"/maintenance?game={game}")
    except Exception:
        app.logger.exception("Could not read web maintenance setting")
        if is_game_api:
            return jsonify({'error': 'maintenance_status_unavailable'}), 503
        return "Game service temporarily unavailable. Please try again later.", 503
    return None


@app.route("/api/maintenance-status")
def web_public_maintenance_status():
    game = request.args.get("game", "")
    try:
        state = web_get_game_maintenance(game) if game in ("plinko", "roulette", "poker", "videoslot", "blackjack", "highlow", "th") else web_get_maintenance_state()
        return jsonify(state)
    except Exception:
        app.logger.exception("Could not read public maintenance status")
        return jsonify({"enabled": True, "message": "The games are temporarily unavailable. Please try again later."}), 503


@app.route("/maintenance")
def web_maintenance_page():
    game = request.args.get("game", "")
    try:
        state = web_get_game_maintenance(game) if game in ("plinko", "roulette", "poker", "videoslot", "highlow") else web_get_maintenance_state()
    except Exception:
        state = {"enabled": True, "message": "The games are temporarily unavailable. Please try again later."}
    if not state["enabled"]:
        return redirect("/")
    return send_from_directory(str(WEB_DIR), "maintenance.html")


@app.route("/owner")
def web_owner_page():
    if not web_is_owner(session.get("user")):
        return "Forbidden", 403
    return send_from_directory(str(WEB_DIR), "owner.html")


@app.route("/api/owner/maintenance", methods=["GET", "POST"])
def web_owner_maintenance_api():
    user = session.get("user")
    if not web_is_owner(user):
        return jsonify({"error": "forbidden"}), 403
    if request.method == "GET":
        try:
            return jsonify({
                "ok": True,
                **web_get_maintenance_state(),
                "games": {
                    game: web_get_game_maintenance(game)
                    for game in WEB_MAINTENANCE_GAMES
                },
            })
        except Exception:
            app.logger.exception("Could not read owner maintenance setting")
            return jsonify({"error": "database_error"}), 503

    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed"}), 403
    payload = request.get_json(silent=True) or {}
    enabled = payload.get("enabled")
    message = payload.get("message", "The games are temporarily unavailable for maintenance.")
    game = payload.get("game")
    if not isinstance(enabled, bool) or not isinstance(message, str) or len(message) > 240:
        return jsonify({"error": "invalid_request"}), 400
    games = payload.get("games")
    if game is not None and game not in WEB_MAINTENANCE_GAMES:
        return jsonify({"error": "invalid_game"}), 400
    if games is not None:
        if not isinstance(games, dict):
            return jsonify({"error": "invalid_games"}), 400
        for game_key, game_value in games.items():
            if game_key not in WEB_MAINTENANCE_GAMES or not isinstance(game_value, dict):
                return jsonify({"error": "invalid_game", "game": game_key}), 400
            if not isinstance(game_value.get("enabled"), bool):
                return jsonify({"error": "invalid_game_setting", "game": game_key}), 400
            game_message = game_value.get("message", message)
            if not isinstance(game_message, str) or len(game_message) > 240:
                return jsonify({"error": "invalid_game_message", "game": game_key}), 400
    try:
        clean_message = message.strip() or "The games are temporarily unavailable for maintenance."
        if games is not None:
            # Save the global switch and every per-game switch in the same request.
            web_set_maintenance_state(enabled, clean_message)
            for game_key, game_value in games.items():
                game_message = game_value.get("message", clean_message).strip() or clean_message
                web_set_game_maintenance(game_key, game_value["enabled"], game_message)
            state = {
                "enabled": web_get_maintenance_state()["enabled"],
                "message": web_get_maintenance_state()["message"],
                "games": {
                    game_key: web_get_game_maintenance(game_key)
                    for game_key in WEB_MAINTENANCE_GAMES
                },
            }
        elif game:
            web_set_game_maintenance(game, enabled, clean_message)
            state = web_get_game_maintenance(game)
        else:
            web_set_maintenance_state(enabled, clean_message)
            state = web_get_maintenance_state()
        return jsonify({"ok": True, **state})
    except Exception:
        app.logger.exception("Could not update owner maintenance setting")
        return jsonify({"error": "database_error"}), 503


def web_oauth_configured():
    return all((app.secret_key, DISCORD_CLIENT_ID, DISCORD_CLIENT_SECRET, DISCORD_REDIRECT_URI, TURSO_DATABASE_URL, TURSO_AUTH_TOKEN))


def web_discord_request(url, data=None, access_token=None):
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

BLACKJACK_VIP_GUILD_ID = "1553043298023637122"
MBOT_VIP_ROLE_ID = "1555989832596070471"

def web_member_has_blackjack_vip(user_id):
    """Check the logged-in Discord account for the configured VIP role ID."""
    if not TOKEN:
        raise RuntimeError("DISCORD_TOKEN is not configured")
    headers = {"Authorization": f"Bot {TOKEN}", "User-Agent": "MBOT-Web/1.0"}
    member_req = Request(
        f"https://discord.com/api/guilds/{BLACKJACK_VIP_GUILD_ID}/members/{user_id}",
        headers=headers,
    )
    try:
        with urlopen(member_req, timeout=10) as response:
            member = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    member_role_ids = {str(role_id) for role_id in member.get("roles", [])}
    return MBOT_VIP_ROLE_ID in member_role_ids


def mbot_is_vip_member(member):
    """Discord-side VIP check; role ID matching only, never display-name matching."""
    if member is None:
        return False
    return any(str(getattr(role, "id", "")) == MBOT_VIP_ROLE_ID for role in getattr(member, "roles", []))


VIP_PLUS_SETTINGS_KEY = "vip_plus_settings"
MBOT_VIP_PLUS_ROLE_ID = "1581299956147552376"


def get_vip_plus_settings():
    data = load_json(VIP_PLUS_SETTINGS_KEY, {})
    return data if isinstance(data, dict) else {}


def vip_plus_role_id():
    settings = get_vip_plus_settings()
    configured = str(settings.get("role_id") or MBOT_VIP_PLUS_ROLE_ID).strip()
    return configured if configured.isdigit() else MBOT_VIP_PLUS_ROLE_ID


def web_member_has_vip_plus(user_id):
    """Check the separately configured VIP+ role, without changing ordinary VIP access."""
    role_id = vip_plus_role_id()
    if not role_id or not TOKEN:
        return False
    headers = {"Authorization": f"Bot {TOKEN}", "User-Agent": "MBOT-Web/1.0"}
    member_req = Request(
        f"https://discord.com/api/guilds/{BLACKJACK_VIP_GUILD_ID}/members/{user_id}",
        headers=headers,
    )
    try:
        with urlopen(member_req, timeout=10) as response:
            member = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise
    return role_id in {str(value) for value in member.get("roles", [])}


def mbot_is_vip_plus_member(member):
    role_id = vip_plus_role_id()
    return bool(role_id and member is not None and any(
        str(getattr(role, "id", "")) == role_id
        for role in getattr(member, "roles", [])
    ))


def mbot_vip_payout(base_payout, is_vip, stake=0):
    """Increase only net winnings by the configured VIP+ percentage."""
    amount, wager = max(0, int(base_payout)), max(0, int(stake))
    percent = max(0, min(1000, int(get_vip_plus_settings().get("payout_bonus_percent", 10))))
    if not is_vip or amount <= wager or percent == 0:
        return amount
    return amount + ((amount - wager) * percent + 99) // 100


def mbot_vip_cashback(bet, is_vip, won):
    """Return configured cashback only on a completed net loss."""
    amount = max(0, int(bet))
    percent = max(0, min(100, int(get_vip_plus_settings().get("cashback_percent", 5))))
    return (amount * percent + 99) // 100 if is_vip and not won and amount and percent else 0


def web_vip_adjust_settlement(user_id, stake, payout):
    """Apply separately configured VIP+ benefits to a completed Web-game settlement."""
    wager, gross = max(0, int(stake)), max(0, int(payout))
    try:
        is_vip = web_member_has_vip_plus(str(user_id))
    except Exception:
        app.logger.exception("VIP+ role lookup failed; settling without VIP+ benefits")
        is_vip = False
    adjusted = mbot_vip_payout(gross, is_vip, wager)
    cashback = mbot_vip_cashback(wager, is_vip, adjusted >= wager)
    return adjusted, cashback, is_vip


def web_slot_get_free_games(discord_user_id):
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='web_videoslot_state'"
            )
            if cursor.fetchone() is None:
                return 0
            cursor.execute("SELECT free_games FROM web_videoslot_state WHERE user_id=?", (str(discord_user_id),))
            row = cursor.fetchone()
    return int(row[0]) if row else 0


def web_read_owo_score(discord_user_id):
    """Read the independent Mbot Web OWO score ledger."""
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT balance FROM web_owo_balances WHERE user_id = ?",
                (str(discord_user_id),),
            )
            row = cursor.fetchone()
    return int(row[0]) if row else 0


def web_update_owo_score(discord_user_id, *, change=None, set_to=None):
    """Atomically change or set the shared Web OWO score balance."""
    if not TURSO_DATABASE_URL:
        raise RuntimeError("TURSO_DATABASE_URL is required")
    if (change is None) == (set_to is None):
        raise ValueError("Specify exactly one of change or set_to")
    uid = str(discord_user_id)
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_owo_balances (
                    user_id TEXT PRIMARY KEY,
                    balance BIGINT NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute(
                "INSERT INTO web_owo_balances(user_id,balance) VALUES(?,0) ON CONFLICT(user_id) DO NOTHING",
                (uid,),
            )
            cursor.execute(
                "SELECT balance FROM web_owo_balances WHERE user_id=?",
                (uid,),
            )
            before = int(cursor.fetchone()[0] or 0)
            after = int(set_to) if set_to is not None else before + int(change)
            if after < 0:
                raise ValueError("insufficient_balance")
            cursor.execute(
                "UPDATE web_owo_balances SET balance=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                (after, uid),
            )
    return before, after


def web_read_score(discord_user_id):
    # Botが使用しているscores.jsonを読み取り専用で参照する。
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key = ?",
                (str(discord_user_id), SCORE_DATA_KEY),
            )
            row = cursor.fetchone()
    if row is None or row[0] is None:
        return 0
    try:
        return int(row[0])
    except (TypeError, ValueError):
        return 0

def web_get_language(discord_user_id):
    """Read per-Discord-account language preference from Turso. English is the default."""
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_user_preferences (
                    user_id TEXT PRIMARY KEY,
                    language TEXT NOT NULL DEFAULT 'en',
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            cursor.execute(
                "SELECT language FROM web_user_preferences WHERE user_id = ?",
                (str(discord_user_id),),
            )
            row = cursor.fetchone()
    return row[0] if row and row[0] in ("ja", "en") else "en"


@app.route("/api/preferences/language", methods=["GET", "POST"])
def web_language_preference():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503

    if request.method == "GET":
        try:
            return jsonify({"ok": True, "language": web_get_language(user["id"])})
        except Exception:
            app.logger.exception("Could not read web language preference")
            return jsonify({"error": "database_error"}), 503

    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed"}), 403
    payload = request.get_json(silent=True) or {}
    language = payload.get("language")
    if language not in ("ja", "en"):
        return jsonify({"error": "invalid_language", "message": "Choose Japanese or English."}), 400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_user_preferences (
                        user_id TEXT PRIMARY KEY,
                        language TEXT NOT NULL DEFAULT 'en',
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    INSERT INTO web_user_preferences (user_id, language, updated_at)
                    VALUES (?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id) DO UPDATE
                    SET language = EXCLUDED.language, updated_at = CURRENT_TIMESTAMP
                """, (str(user["id"]), language))
        return jsonify({"ok": True, "language": language})
    except Exception:
        app.logger.exception("Could not save web language preference")
        return jsonify({"error": "database_error"}), 503




def web_get_preferences(discord_user_id):
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS web_user_preferences (
                    user_id TEXT PRIMARY KEY,
                    language TEXT NOT NULL DEFAULT 'en',
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            ensure_column(cursor, "web_user_preferences", "theme TEXT NOT NULL DEFAULT 'dark'")
                    ensure_column(cursor, "web_user_preferences", "currency TEXT NOT NULL DEFAULT '$'")
            cursor.execute(
                "SELECT language, theme, currency FROM web_user_preferences WHERE user_id = ?",
                (str(discord_user_id),),
            )
            row = cursor.fetchone()
    if not row:
        return {"language": "en", "theme": "dark", "currency": "$"}
    return {
        "language": row[0] if row[0] in ("ja", "en") else "en",
        "theme": row[1] if row[1] in ("dark", "light") else "dark",
        "currency": row[2] if row[2] in ("$", "OWO") else "$",
    }


@app.route("/api/preferences", methods=["GET", "POST"])
def web_preferences_api():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    if request.method == "GET":
        try:
            return jsonify({"ok": True, **web_get_preferences(user["id"])})
        except Exception:
            app.logger.exception("Could not read web preferences")
            return jsonify({"error": "database_error"}), 503
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed"}), 403
    payload = request.get_json(silent=True) or {}
    language = payload.get("language")
    theme = payload.get("theme")
    currency = payload.get("currency")
    if language not in ("ja", "en") or theme not in ("dark", "light") or currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_preferences"}), 400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_user_preferences (
                        user_id TEXT PRIMARY KEY,
                        language TEXT NOT NULL DEFAULT 'en',
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                ensure_column(cursor, "web_user_preferences", "theme TEXT NOT NULL DEFAULT 'dark'")
                ensure_column(cursor, "web_user_preferences", "currency TEXT NOT NULL DEFAULT '$'")
                cursor.execute("""
                    INSERT INTO web_user_preferences (user_id, language, theme, currency, updated_at)
                    VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id) DO UPDATE SET
                        language = EXCLUDED.language,
                        theme = EXCLUDED.theme,
                        currency = EXCLUDED.currency,
                        updated_at = CURRENT_TIMESTAMP
                """, (str(user["id"]), language, theme, currency))
        return jsonify({"ok": True, "language": language, "theme": theme, "currency": currency})
    except Exception:
        app.logger.exception("Could not save web preferences")
        return jsonify({"error": "database_error"}), 503


@app.route("/api/win-history")
def web_win_history_api():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required"}), 401
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_user_win_history (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        game TEXT NOT NULL,
                        currency TEXT NOT NULL DEFAULT '$',
                        net_win BIGINT NOT NULL,
                        balance_after BIGINT NOT NULL,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    SELECT game, currency, net_win, balance_after, created_at
                    FROM web_user_win_history
                    WHERE user_id = ?
                    ORDER BY created_at DESC, id DESC
                    LIMIT 50
                """, (str(user["id"]),))
                rows = cursor.fetchall()
        return jsonify({"ok": True, "wins": [
            {"game": row[0], "currency": row[1], "net_win": int(row[2]),
             "balance_after": int(row[3]), "created_at": to_isoformat(row[4])}
            for row in rows
        ]})
    except Exception:
        app.logger.exception("Could not read web win history")
        return jsonify({"error": "history_unavailable"}), 503


def web_th_csrf_ok():
    expected=session.get("web_csrf_token")
    supplied=request.headers.get("X-CSRF-Token","")
    return bool(expected and supplied and secrets.compare_digest(expected,supplied))

def web_th_create_state(bet,lane,settings):
    diamonds={str(i):(random.randrange(TH_BROWN_DEPTH) if random.random()*100<settings.get("th_diamond_chance",70) else None) for i in range(TH_LANES)}
    chest=None
    if random.random()*100<settings.get("th_chest_chance",25):
        below=[[i,d] for i in range(TH_LANES) for d in range(TH_BROWN_DEPTH) if diamonds[str(i)] is not None and d>diamonds[str(i)]]
        possible=[[i,d] for i in range(TH_LANES) for d in range(TH_BROWN_DEPTH) if diamonds[str(i)]!=d]
        if below and random.random()<.80: chest=random.choice(below)
        elif possible: chest=random.choice(possible)
    rocks=[]
    for i in range(TH_LANES):
        if random.random()*100<settings.get("th_rock_chance",50):
            possible=[d for d in range(TH_BROWN_DEPTH) if diamonds[str(i)]!=d and chest != [i,d]]
            if possible: rocks.append([i,random.choice(possible)])
    return {"round_id":secrets.token_hex(12),"bet":int(bet),"lane":int(lane)-1,"money_cell":[random.randrange(TH_LANES),random.randrange(TH_GREEN_DEPTH)],"diamonds":diamonds,"chest":chest,"rocks":rocks,"depths":[0]*TH_LANES,"revealed":[[None]*9 for _ in range(TH_LANES)],"total_digs":0,"profit":0,"found":[],"finished":False}

def web_th_public(state,score):
    board=[]
    for depth in range(9):
        row=[]
        for lane in range(TH_LANES):
            cell=state["revealed"][lane][depth]
            if cell is None and state.get("finished"):
                if depth<TH_GREEN_DEPTH: cell="💰" if state["money_cell"]==[lane,depth] else "🟩"
                else:
                    brown=depth-TH_GREEN_DEPTH
                    if state["diamonds"].get(str(lane))==brown: cell="💎"
                    elif state.get("chest")==[lane,brown]: cell="🪎"
                    elif [lane,brown] in state["rocks"]: cell="🪨"
                    else: cell="🟫"
            elif cell is None: cell="🟩" if depth<TH_GREEN_DEPTH else "🟫"
            row.append(cell)
        board.append(row)
    return {"round_id":state.get("round_id"),"bet":int(state["bet"]),"lane":int(state["lane"]),"depths":state["depths"],"total_digs":int(state["total_digs"]),"profit":int(state["profit"]),"finished":bool(state["finished"]),"board":board,"found":state.get("found",[]),"balance":int(score),"currency":state.get("currency","$")}

def web_th_ensure_table(cursor):
    cursor.execute("CREATE TABLE IF NOT EXISTS web_treasure_hunt_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")

@app.route("/api/th/state")
def web_th_state_api():
    user=session.get("user")
    if not isinstance(user,dict) or not user.get("id"): return jsonify({"error":"login_required","message":"Discordログインが必要です。"}),401
    try:
        with connect() as con:
            with con.cursor() as cur:
                web_th_ensure_table(cur)
                cur.execute("SELECT state FROM web_treasure_hunt_games WHERE user_id=?",(str(user["id"]),))
                row=cur.fetchone(); state=row[0] if row else None
                requested_currency=str(request.args.get("currency","$")).upper()
                if requested_currency not in ("$","OWO"): requested_currency="$"
                active=state if isinstance(state,dict) and state.get("round_id") and not state.get("finished") else None
                currency=str(active.get("currency") or requested_currency).upper() if active else requested_currency
                if currency not in ("$","OWO"): currency=requested_currency
                score=web_hl_score(cur,str(user["id"]),currency)
        return jsonify({"active":web_th_public(active,score) if active else None,"balance":score,"currency":currency})
    except Exception:
        app.logger.exception("Web TH state error")
        return jsonify({"error":"treasure_hunt_unavailable","message":"ゲーム情報を読み込めませんでした。"}),503

@app.route("/api/th/start",methods=["POST"])
def web_th_start_api():
    user=session.get("user")
    if not isinstance(user,dict) or not user.get("id"): return jsonify({"error":"login_required"}),401
    if not web_th_csrf_ok(): return jsonify({"error":"csrf_failed","message":"ページを再読み込みしてください。"}),403
    data=request.get_json(silent=True) or {}; bet=data.get("bet"); lane=data.get("lane")
    currency=str(data.get("currency","$")).upper()
    if currency not in ("$","OWO"): return jsonify({"error":"invalid_currency","message":"通貨を選択してね。"}),400
    if isinstance(bet,bool) or not isinstance(bet,int) or not 1<=bet<=1000000: return jsonify({"error":"invalid_bet","message":"BETは1〜1,000,000で指定してね。"}),400
    if isinstance(lane,bool) or not isinstance(lane,int) or not 1<=lane<=TH_LANES: return jsonify({"error":"invalid_lane"}),400
    uid=str(user["id"])
    try:
        settings=get_server_settings(None)
        with connect() as con:
            with con.cursor() as cur:
                web_th_ensure_table(cur)
                cur.execute("INSERT INTO web_treasure_hunt_games(user_id,state) VALUES(?,'{}') ON CONFLICT(user_id) DO NOTHING",(uid,))
                cur.execute("SELECT state FROM web_treasure_hunt_games WHERE user_id=?",(uid,))
                old=cur.fetchone()[0]
                if old and old.get("round_id") and not old.get("finished"): return jsonify({"error":"active_round","message":"進行中のゲームがあります。"}),409
                score=web_hl_score(cur,uid,currency); state=web_th_create_state(bet,lane,settings)
                state["currency"]=currency
                cur.execute("UPDATE web_treasure_hunt_games SET state=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",(json.dumps(state,ensure_ascii=False),uid))
        return jsonify(web_th_public(state,score))
    except Exception:
        app.logger.exception("Web TH start error")
        return jsonify({"error":"treasure_hunt_start_failed","message":"ゲームを開始できませんでした。"}),503

@app.route("/api/th/action",methods=["POST"])
def web_th_action_api():
    user=session.get("user")
    if not isinstance(user,dict) or not user.get("id"): return jsonify({"error":"login_required"}),401
    if not web_th_csrf_ok(): return jsonify({"error":"csrf_failed","message":"ページを再読み込みしてください。"}),403
    action=str((request.get_json(silent=True) or {}).get("action","")).lower()
    if action not in ("dig","all","fin"): return jsonify({"error":"invalid_action"}),400
    uid=str(user["id"])
    try:
        settings=get_server_settings(None)
        with connect() as con:
            with con.cursor() as cur:
                web_th_ensure_table(cur)
                cur.execute("SELECT state FROM web_treasure_hunt_games WHERE user_id=?",(uid,))
                row=cur.fetchone()
                if not row or not row[0] or not row[0].get("round_id") or row[0].get("finished"): return jsonify({"error":"no_active_round","message":"進行中のゲームがありません。"}),404
                state=row[0]; currency=str(state.get("currency","$")).upper()
                if currency not in ("$","OWO"): currency="$"
                before=web_hl_score(cur,uid,currency); lane=int(state["lane"]); start=int(state["depths"][lane])
                if action=="fin": state["finished"]=True; after=before
                else:
                    if start>=9: return jsonify({"error":"lane_finished"}),409
                    end=9 if action=="all" else min(9,start+1); bet=int(state["bet"])
                    total_cost=sum(bet*(2 if d>=3 and [lane,d-3] in state["rocks"] else 1) for d in range(start,end))
                    if before<total_cost: return jsonify({"error":"insufficient_balance","message":"残高が足りないよ。必要額："+format(total_cost,",")+" / 残高："+format(before,",")}),400
                    after=before
                    for depth in range(start,end):
                        brown=depth-3; rock=depth>=3 and [lane,brown] in state["rocks"]; cost=bet*(2 if rock else 1)
                        after-=cost; state["profit"]-=cost; state["total_cost"]=int(state.get("total_cost",0))+cost; state["total_digs"]+=1; result=None
                        if depth<3:
                            if state["money_cell"]==[lane,depth]:
                                mult=random.randint(int(settings.get("th_green_min_multiplier",9)),int(settings.get("th_green_max_multiplier",15)))
                                payout=bet*mult; after+=payout; state["profit"]+=payout; state["revealed"][lane][depth]="💰"
                                result={"icon":"💰","name":"Green Money","multiplier":mult,"payout":payout}
                            else: state["revealed"][lane][depth]="⬛"
                        elif rock:
                            state["revealed"][lane][depth]="🪨"; result={"icon":"🪨","name":"ROCK","cost":cost}
                        elif state["diamonds"].get(str(lane))==brown:
                            name=random.choices(["Small Dia","Medium Dia","BIG Dia"],weights=[75,24,1],k=1)[0]; key={"Small Dia":"small","Medium Dia":"medium","BIG Dia":"big"}[name]
                            payouts=settings.get("th_diamond_payouts",{"small":5,"medium":15,"big":75}); mult=int(payouts.get(key,{"small":5,"medium":15,"big":75}[key]))
                            payout=bet*mult; after+=payout; state["profit"]+=payout; state["revealed"][lane][depth]="💎"
                            result={"icon":"💎","name":name,"multiplier":mult,"payout":payout}
                        elif state.get("chest")==[lane,brown]:
                            mult=int(settings.get("th_chest_payout",150)); payout=bet*mult; after+=payout; state["profit"]+=payout; state["revealed"][lane][depth]="🪎"
                            result={"icon":"🪎","name":"TREASURE CHEST","multiplier":mult,"payout":payout}
                        else: state["revealed"][lane][depth]="⬛"
                        state["depths"][lane]=depth+1
                        if result: state.setdefault("found",[]).append(result)
                    if state["depths"][lane]>=9: state["finished"]=True
                    if state.get("finished") and not state.get("vip_cashback_applied"):
                        try:
                            is_vip = web_member_has_vip_plus(uid)
                        except Exception:
                            app.logger.exception("VIP+ role lookup failed for Treasure Hunt")
                            is_vip = False
                        total_cost = int(state.get("total_cost", 0))
                        net_profit = int(state.get("profit", 0))
                        gross_payout = max(0, total_cost + net_profit)
                        adjusted_payout = mbot_vip_payout(gross_payout, is_vip, total_cost)
                        vip_bonus = max(0, adjusted_payout - gross_payout)
                        vip_cashback = mbot_vip_cashback(total_cost, is_vip, net_profit < 0)
                        after += vip_bonus + vip_cashback
                        state["vip_bonus"] = vip_bonus
                        state["vip_cashback"] = vip_cashback
                        state["vip_cashback_applied"] = True
                    web_hl_set_score(cur,uid,after,currency)
                cur.execute("UPDATE web_treasure_hunt_games SET state=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",(json.dumps(state,ensure_ascii=False),uid))
        change=int(after-before)
        if action!="fin": schedule_web_coin_log(user,"TREASURE HUNT",action.upper(),change,before,after,"Lane "+str(lane+1)+" / Digs "+str(state["total_digs"]),payout=max(0,change))
        out=web_th_public(state,after); out["results"]=state.get("found",[])[-5:]
        out["message"]="FIN — ゲーム終了。" if action=="fin" else ("ALL DIG 完了。" if action=="all" else "1マス掘りました。")
        return jsonify(out)
    except Exception:
        app.logger.exception("Web TH action error")
        return jsonify({"error":"treasure_hunt_action_failed","message":"掘削処理に失敗しました。"}),503


@app.route("/highlow")
def web_highlow_page():
    return send_from_directory(str(WEB_DIR), "highlow.html")

@app.route("/th")
def web_treasure_hunt_page():
    return send_from_directory(str(WEB_DIR), "th.html")


def web_excavation_new_state(currency):
    # 245 stored coordinates; the bottom eight visible rows are reserved for chests.
    blocks = []
    for y in range(7):
        for x in range(35):
            visible_row = (x % 5) * 7 + y
            blocks.append({
                "id": "rock-%s-%s" % (x, y),
                "type": "rock", "icon": "", "x": x, "y": y,
                "w": 1, "h": 1, "hp": 1, "max_hp": 1,
                "alive": visible_row < 27, "reward": 0
            })
    return {
        "board_version": 4, "board_width": 35, "board_height": 7,
        "sector_width": 5, "visible_rows": 27, "chest_rows": 8,
        "currency": currency, "spins": 0,
        "opened": [], "jpc": False, "blocks": blocks
    }


def web_excavation_normalize_state(state, currency):
    # Keep the remaining-rock count per lane, compress damage into the visible
    # 27-row rock section, and reserve the bottom eight rows for three chests.
    if not isinstance(state, dict) or len(state.get("blocks", [])) != 245:
        fresh = web_excavation_new_state(currency)
        if isinstance(state, dict):
            fresh["spins"] = int(state.get("spins", 0) or 0)
        return fresh

    if state.get("board_version") not in (2, 3, 4):
        fresh = web_excavation_new_state(currency)
        fresh["spins"] = int(state.get("spins", 0) or 0)
        return fresh

    blocks = state["blocks"]
    for lane in range(7):
        sector = [
            block for block in blocks
            if lane * 5 <= int(block.get("x", -1)) < lane * 5 + 5
        ]
        sector.sort(key=lambda block: (int(block["x"]) % 5, int(block["y"])))
        alive_count = min(27, sum(1 for block in sector if block.get("alive", True)))
        first_alive = 27 - alive_count
        for index, block in enumerate(sector):
            block["alive"] = first_alive <= index < 27
            block["hp"] = 1 if block["alive"] else 0

    state["board_version"] = 4
    state["board_width"] = 35
    state["board_height"] = 7
    state["sector_width"] = 5
    state["visible_rows"] = 27
    state["chest_rows"] = 8
    state["currency"] = currency
    return state

def web_excavation_ensure_tables(cursor, uid, currency):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_excavation_games (
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            state TEXT NOT NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, currency)
        )
    """)
    if currency == "OWO":
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS web_owo_balances (
                user_id TEXT PRIMARY KEY,
                balance BIGINT NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        cursor.execute(
            "INSERT INTO web_owo_balances (user_id, balance) VALUES (?, 0) ON CONFLICT (user_id) DO NOTHING",
            (uid,)
        )
    else:
        _ensure_json_table(cursor)
        cursor.execute("""
            INSERT INTO bot_json_data (data_key, payload, updated_at)
            VALUES (?, json_object(?, 0), CURRENT_TIMESTAMP)
            ON CONFLICT (data_key) DO NOTHING
        """, (SCORE_DATA_KEY, uid))


def web_excavation_get_score(cursor, uid, currency):
    if currency == "OWO":
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (uid,))
    else:
        cursor.execute(
            "SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?",
            (uid, SCORE_DATA_KEY)
        )
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0


def web_excavation_set_score(cursor, uid, value, currency):
    if currency == "OWO":
        cursor.execute(
            "UPDATE web_owo_balances SET balance=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
            (int(value), uid)
        )
    else:
        cursor.execute("""
            UPDATE bot_json_data
            SET payload=json_set(COALESCE(payload, '{}'), '$.' || json_quote(?), ?),
                updated_at=CURRENT_TIMESTAMP
            WHERE data_key=?
        """, (uid, int(value), SCORE_DATA_KEY))


def web_excavation_find_matches(reels):
    matches = []
    attacks = []
    for row_index, row in enumerate(reels):
        col = 0
        while col < len(row):
            if row[col] != "⛏️":
                col += 1
                continue
            end = col + 1
            while end < len(row) and row[end] == "⛏️":
                end += 1
            power = end - col
            # ツルハシは1個から有効。連続数がそのまま掘削パワー倍率になる。
            for hit_col in range(col, end):
                matches.append({"row": row_index, "col": hit_col, "power": power})
            attacks.append({
                "row": row_index,
                "col": (col + end - 1) // 2,
                "power": power,
                "symbol": "⛏️",
                "cells": [{"row": row_index, "col": hit_col} for hit_col in range(col, end)]
            })
            col = end
    return matches, attacks


@app.route("/api/excavation/state")
def web_excavation_state_api():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required", "message": "Discordログインが必要です。"}), 401
    currency = str(request.args.get("currency", "$")).upper()
    if currency not in ("$", "OWO"):
        currency = "$"
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_excavation_ensure_tables(cursor, uid, currency)
                cursor.execute(
                    "INSERT INTO web_excavation_games (user_id, currency, state) VALUES (?, ?, ?) ON CONFLICT (user_id, currency) DO NOTHING",
                    (uid, currency, json.dumps(web_excavation_new_state(currency), ensure_ascii=False))
                )
                cursor.execute(
                    "SELECT state FROM web_excavation_games WHERE user_id=? AND currency=?",
                    (uid, currency)
                )
                stored_state = cursor.fetchone()[0]
                state = web_excavation_normalize_state(stored_state, currency)
                if state != stored_state:
                    cursor.execute(
                        "UPDATE web_excavation_games SET state=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND currency=?",
                        (json.dumps(state, ensure_ascii=False), uid, currency)
                    )
                score = web_excavation_get_score(cursor, uid, currency)
        return jsonify({"ok": True, "state": state, "balance": score})
    except Exception:
        app.logger.exception("Excavation state API failed")
        return jsonify({"error": "excavation_unavailable", "message": "発掘データを読み込めませんでした。"}), 503


@app.route("/api/excavation/spin", methods=["POST"])
def web_excavation_spin_api():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    data = request.get_json(silent=True) or {}
    currency = str(data.get("currency", "$")).upper()
    bet = data.get("bet")
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    if isinstance(bet, bool) or bet != 250:
        return jsonify({"error": "invalid_bet", "message": "BETは250固定です。"}), 400
    uid = str(user["id"])
    symbols = ["⛏️", "💎", "🪙", "🏺", "🦴", "🔮"]
    reels = [[random.choice(symbols) for _ in range(7)] for _ in range(3)]
    matches, attack_specs = web_excavation_find_matches(reels)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_excavation_ensure_tables(cursor, uid, currency)
                cursor.execute(
                    "INSERT INTO web_excavation_games (user_id, currency, state) VALUES (?, ?, ?) ON CONFLICT (user_id, currency) DO NOTHING",
                    (uid, currency, json.dumps(web_excavation_new_state(currency), ensure_ascii=False))
                )
                cursor.execute(
                    "SELECT state FROM web_excavation_games WHERE user_id=? AND currency=?",
                    (uid, currency)
                )
                stored_state = cursor.fetchone()[0]
                state = web_excavation_normalize_state(stored_state, currency)
                before = web_excavation_get_score(cursor, uid, currency)
                if before < 250:
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りません。必要スコア：250"}), 400
                after = before - 250
                state["spins"] = int(state.get("spins", 0)) + 1
                attack_results = []
                for attack in attack_specs:
                    reel_col = int(attack["col"])
                    sector_start = reel_col * 5
                    sector_end = sector_start + 5
                    # One reel lane maps to one contiguous 5x7 sector (35 rocks).
                    targets = [
                        block for block in state["blocks"]
                        if block.get("alive")
                        and sector_start <= int(block["x"]) < sector_end
                        and ((int(block["x"]) % 5) * 7 + int(block["y"])) < 27
                    ]
                    # Match the UI's vertical lane order: five x-slices, each with seven y-cells.
                    targets.sort(key=lambda block: (int(block["x"]), int(block["y"])))
                    power = max(1, int(attack.get("power", 1)))
                    removed = []
                    for target in targets[:power]:
                        target["hp"] = 0
                        target["alive"] = False
                        removed.append({"x": int(target["x"]), "y": int(target["y"])})
                    remaining_in_sector = sum(
                        1 for block in state["blocks"]
                        if block.get("alive")
                        and sector_start <= int(block["x"]) < sector_end
                        and ((int(block["x"]) % 5) * 7 + int(block["y"])) < 27
                    )
                    remaining_total = sum(
                        1 for block in state["blocks"]
                        if block.get("alive")
                        and ((int(block["x"]) % 5) * 7 + int(block["y"])) < 27
                    )
                    attack_results.append({
                        "row": int(attack["row"]), "col": reel_col,
                        "sector": reel_col, "target": "sector-%s" % reel_col,
                        "power": power, "removed": removed,
                        "destroyed": bool(removed), "reward": 0,
                        "remaining_in_sector": remaining_in_sector,
                        "remaining_total": remaining_total
                    })
                web_excavation_set_score(cursor, uid, after, currency)
                cursor.execute(
                    "UPDATE web_excavation_games SET state=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=? AND currency=?",
                    (json.dumps(state, ensure_ascii=False), uid, currency)
                )
        change = after - before
        schedule_web_coin_log(
            user, "EXCAVATION", "DIG / SPIN", change, before, after,
            "BET 250 / %s matches / %s attacks" % (len(matches), len(attack_results)),
            payout=max(0, change)
        )
        return jsonify({
            "ok": True, "state": state, "balance": after, "reels": reels,
            "matches": matches, "attacks": attack_results
        })
    except Exception:
        app.logger.exception("Excavation spin API failed")
        return jsonify({"error": "excavation_spin_failed", "message": "スピン処理に失敗しました。"}), 503


@app.route("/api/excavation/reset", methods=["POST"])
def web_excavation_reset_api():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    data = request.get_json(silent=True) or {}
    currency = str(data.get("currency", "$")).upper()
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_excavation_ensure_tables(cursor, uid, currency)
                state = web_excavation_new_state(currency)
                cursor.execute("""
                    INSERT INTO web_excavation_games (user_id, currency, state, updated_at)
                    VALUES (?, ?, ?, CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id, currency) DO UPDATE
                    SET state=EXCLUDED.state, updated_at=CURRENT_TIMESTAMP
                """, (uid, currency, json.dumps(state, ensure_ascii=False)))
                score = web_excavation_get_score(cursor, uid, currency)
        return jsonify({"ok": True, "state": state, "balance": score})
    except Exception:
        app.logger.exception("Excavation reset API failed")
        return jsonify({"error": "excavation_reset_failed", "message": "発掘フィールドをリセットできませんでした。"}), 503


@app.route("/excavation")
def web_excavation_page():
    return send_from_directory(str(WEB_DIR), "excavation.html")



# ==================================================
# Web HIGH & LOW API
# ==================================================
HL_WEB_SUITS = ["♠", "♣", "♦", "♥"]

def web_hl_deck():
    # Web HIGH & LOW uses all 52 unique cards. Shuffle the full deck, then
    # reject orders with adjacent equal ranks so repeated rank pairs do not
    # dominate the visible sequence. No cards are removed or duplicated.
    cards=[{"suit":s,"value":v} for s in HL_WEB_SUITS for v in range(1,14)]
    for _ in range(500):
        random.shuffle(cards)
        if all(cards[i]["value"] != cards[i-1]["value"] for i in range(1,len(cards))):
            return cards
    # Extremely defensive fallback: swap any adjacent duplicate with a later
    # card of a different rank while preserving the complete 52-card deck.
    for i in range(1,len(cards)):
        if cards[i]["value"] == cards[i-1]["value"]:
            j=next((j for j in range(i+1,len(cards)) if cards[j]["value"] != cards[i-1]["value"] and (j+1==len(cards) or cards[j+1]["value"] != cards[i]["value"])),None)
            if j is not None:
                cards[i],cards[j]=cards[j],cards[i]
    return cards

def web_hl_score(cursor, uid, currency="$"):
    if currency == "OWO":
        cursor.execute("INSERT INTO web_owo_balances (user_id, balance) VALUES (?, 0) ON CONFLICT (user_id) DO NOTHING", (str(uid),))
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (str(uid),))
        row=cursor.fetchone()
    else:
        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?",
                       (str(uid), str(SCORES_FILE)))
        row=cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0

def web_hl_set_score(cursor, uid, value, currency="$"):
    if currency == "OWO":
        cursor.execute("UPDATE web_owo_balances SET balance=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                       (int(value), str(uid)))
    else:
        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",
                       (str(uid),int(value),str(SCORES_FILE)))

def web_hl_public(state, score):
    return {"ok":True,"state":state,"balance":int(score)}

@app.route("/api/highlow/state")
def web_api_highlow_state():
    user=session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_highlow_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                cursor.execute("SELECT state FROM web_highlow_games WHERE user_id=?",(str(user["id"]),))
                row=cursor.fetchone()
                game_state=row[0] if row else None
                requested_currency=str(request.args.get("currency","$")).upper()
                if requested_currency not in ("$","OWO"):
                    requested_currency="$"
                # Keep the currency of an active round, but allow switching currency
                # after a finished round instead of inheriting stale state.
                if game_state and not game_state.get("finished"):
                    currency=str(game_state.get("currency") or requested_currency).upper()
                else:
                    currency=requested_currency
                if currency not in ("$","OWO"):
                    currency=requested_currency
                score=web_hl_score(cursor,str(user["id"]),currency)
        return jsonify(web_hl_public(game_state,score))
    except Exception:
        app.logger.exception("HIGHLOW state failed")
        return jsonify({"error":"highlow_unavailable"}),503

@app.route("/api/highlow/start",methods=["POST"])
def web_api_highlow_start():
    user=session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    csrf=session.get("web_csrf_token"); supplied=request.headers.get("X-CSRF-Token","")
    if not csrf or not supplied or not secrets.compare_digest(csrf,supplied):
        return jsonify({"error":"csrf_failed"}),403
    payload=request.get_json(silent=True) or {}
    bet=payload.get("bet")
    mode=str(payload.get("mode","normal")).lower()
    currency=str(payload.get("currency","$")).upper()
    if currency not in ("$","OWO"):
        return jsonify({"error":"invalid_currency","message":"通貨を選択してね。"}),400
    if mode not in ("normal","no_same"):
        return jsonify({"error":"invalid_mode"}),400
    if isinstance(bet,bool) or not isinstance(bet,int) or bet<5 or bet>1000000:
        return jsonify({"error":"invalid_bet","message":"BETは5〜1,000,000 scoreで指定してね。"}),400
    uid=str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_highlow_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                cursor.execute("INSERT INTO web_highlow_games(user_id,state) VALUES(?,'{}') ON CONFLICT(user_id) DO NOTHING",(uid,))
                cursor.execute("SELECT state FROM web_highlow_games WHERE user_id=?",(uid,))
                old=cursor.fetchone()[0]
                if old and not old.get("finished"):
                    return jsonify({"error":"game_active","message":"進行中のゲームがあるよ。"}),409
                before=web_hl_score(cursor,uid,currency)
                if before<bet:
                    return jsonify({"error":"insufficient_score","message":"スコアが足りないよ。"}),400
                web_hl_set_score(cursor,uid,before-bet,currency)
                deck=web_hl_deck()
                current=deck.pop(); nxt=deck.pop(); right=deck.pop()
                state={"bet":bet,"mode":mode,"currency":currency,"prize":bet,"streak":0,"current":current,"next":nxt,"right":right,
                       "deck":deck,"history":[],"finished":False,"payout":0,
                       "last_result":"スタート！ "+("HIGH / LOW を選んでね。" if mode=="no_same" else "HIGH / LOW / SAME を選んでね。")}
                cursor.execute("UPDATE web_highlow_games SET state=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                               (json.dumps(state,ensure_ascii=False),uid))
                after=before-bet
        schedule_web_coin_log({**user, "currency": currency},"ハイ＆ロー","START",-bet,before,after,"BET "+format(bet,",")+" score")
        return jsonify(web_hl_public(state,after))
    except Exception:
        app.logger.exception("HIGHLOW start failed")
        return jsonify({"error":"highlow_unavailable"}),503

@app.route("/api/highlow/action",methods=["POST"])
def web_api_highlow_action():
    user=session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    csrf=session.get("web_csrf_token"); supplied=request.headers.get("X-CSRF-Token","")
    if not csrf or not supplied or not secrets.compare_digest(csrf,supplied):
        return jsonify({"error":"csrf_failed"}),403
    action=str((request.get_json(silent=True) or {}).get("action","")).lower()
    if action not in ("high","low","same","fin"):
        return jsonify({"error":"invalid_action"}),400
    uid=str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT state FROM web_highlow_games WHERE user_id=?",(uid,))
                row=cursor.fetchone()
                if not row:return jsonify({"error":"no_game"}),404
                state=row[0]
                if not state or state.get("finished"):
                    return jsonify({"error":"game_finished"}),409
                currency=state.get("currency","$")
                before=web_hl_score(cursor,uid,currency)
                bet=int(state["bet"]); event=action.upper()
                state["last_won"]=0
                if action=="fin":
                    payout=int(state.get("prize",bet))
                    web_hl_set_score(cursor,uid,before+payout,currency)
                    state.update({"finished":True,"payout":payout,"last_won":payout,"last_result":"FIN：スコアを確定したよ。"})
                else:
                    current=state["current"]; nxt=state["next"]; right=state.get("right")
                    oldv=int(current["value"]); newv=int(nxt["value"])
                    is_no_same=state.get("mode")=="no_same"
                    if action=="same" and is_no_same:
                        return jsonify({"error":"same_disabled","message":"SAMEなしモードではHIGH / LOWを選んでね。"}),400
                    tie_redraw=(is_no_same and action in ("high","low")
                                and current["suit"]!="JOKER" and nxt["suit"]!="JOKER"
                                and oldv==newv)
                    if tie_redraw:
                        deck=state.get("deck",[])
                        if right is None:
                            # 引き直し用カードが尽きた場合は、現在の獲得スコアを確定する。
                            payout=int(state.get("prize",bet))
                            state.update({"finished":True,"payout":payout,"last_won":payout,
                                          "last_result":"引き直しカード終了！スコアを確定したよ。"})
                            event="山札終了"
                        else:
                            # 同じ数字なら現在カードを維持し、次のカードだけ自動で引き直す。
                            state["last_result"]="同じ数字！自動で引き直し。"
                            event="SAME引き直し"
                            state["next"]=right
                            state["right"]=deck.pop() if deck else None
                            state["deck"]=deck
                    else:
                        state.setdefault("history",[]).append(current)
                        state["current"]=nxt
                        state["next"]=right
                        if current["suit"]=="JOKER" or nxt["suit"]=="JOKER":
                            state["last_result"]="JOKER：引き分け。スコアはそのまま。"
                        elif action=="same":
                            if oldv==newv:
                                combo_bonus=min(2.00,(int(state.get("streak",0))//3)*0.25)
                                same_multiplier=round(10.0+combo_bonus,2)
                                payout=int(bet*same_multiplier)
                                state.update({"finished":True,"payout":payout,"prize":payout,"last_won":payout,
                                              "last_result":"SAME成功！"+format(same_multiplier,".2f")+"倍スコア確定！（COMBO +"+format(combo_bonus,".2f")+"x）"})
                                event="SAME成功"
                            else:
                                state.update({"finished":True,"payout":0,"last_result":"SAME失敗。ゲーム終了。"})
                                event="SAME失敗"
                        else:
                            if oldv==newv:
                                correct=False
                                state.update({"finished":True,"payout":0,"last_result":"同じ数字！HIGH / LOW は負け。"})
                                event="同数字で敗北"
                            else:
                                correct=(newv>oldv) if action=="high" else (newv<oldv)
                                remaining=state.get("deck",[])
                                eligible=sum(1 for c in remaining+[nxt] if c["suit"]!="JOKER" and ((int(c["value"])>oldv) if action=="high" else (int(c["value"])<oldv)))
                                total=len(remaining)+1
                                combo_bonus=min(2.00,(int(state.get("streak",0))//3)*0.25)
                                if is_no_same:
                                    # SAMEなしは同値を引き直すため、同値カードを除いた確率で
                                    # 基礎還元率92%になるように倍率を計算する。
                                    same_count=sum(1 for c in remaining+[nxt]
                                                   if c["suit"]!="JOKER" and int(c["value"])==oldv)
                                    available=total-same_count
                                    odds=max(1.05,round(available/max(eligible,1)*0.92,2))
                                else:
                                    odds=max(1.05,round(total/max(eligible,1)*0.95,2))
                                # 連勝ボーナスは従来どおり倍率に加算し、SAMEなし補正では減額しない。
                                effective_odds=round(odds+combo_bonus,2)
                                bonus=max(1,int(bet*(effective_odds-1))) if correct else 0
                                state["last_result"]=("正解！ +"+format(bonus,",")+" score（"+str(effective_odds)+"x / COMBO +"+format(combo_bonus,".2f")+"x）") if correct else "不正解！ゲーム終了。"
                            if correct:
                                state["last_won"]=bonus
                                state["streak"]=int(state.get("streak",0))+1
                                state["prize"]=int(state.get("prize",bet))+bonus
                            else:
                                state.update({"finished":True,"payout":0})
                    if not state.get("finished") and not tie_redraw:
                        deck=state.get("deck",[])
                        if not deck:
                            payout=int(state.get("prize",bet))
                            web_hl_set_score(cursor,uid,before+payout,currency)
                            state.update({"finished":True,"payout":payout,"last_won":payout,"last_result":"山札終了！スコアを確定したよ。"})
                        else:
                            state["right"]=deck.pop()
                            state["deck"]=deck
                after=before
                if state.get("finished"):
                    final_payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, bet, int(state.get("payout", 0)))
                    state["payout"] = final_payout
                    state["vip_cashback"] = vip_cashback
                    state["is_vip"] = is_vip
                    after = before + final_payout + vip_cashback
                    web_hl_set_score(cursor,uid,after,currency)
                cursor.execute("UPDATE web_highlow_games SET state=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                               (json.dumps(state,ensure_ascii=False),uid))
        # 開始時にBETを差し引いているため、終了時はBETを引いた純利益で勝利判定する。
        change=(after-before-bet) if state.get("finished") else 0
        schedule_web_coin_log({**user, "currency": currency},"ハイ＆ロー",event,change,before,after,
                              "BET "+format(bet,",")+" · Combo "+str(state.get("streak",0))+" · "+state.get("last_result",""), payout=int(state.get("payout", 0) or 0))
        return jsonify(web_hl_public(state,after))
    except Exception:
        app.logger.exception("HIGHLOW action failed")
        return jsonify({"error":"highlow_action_failed"}),503


@app.route("/api/redeem-code", methods=["POST"])
def web_redeem_code_api():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "message": "Discordログインが必要だよ。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"ok": False, "message": "ページを再読み込みしてね。"}), 403
    payload = request.get_json(silent=True) or {}
    code_value = str(payload.get("code") or "").strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,32}", code_value):
        return jsonify({"ok": False, "message": "コードを確認してね。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_reward_codes (
                        code TEXT PRIMARY KEY, currency TEXT NOT NULL CHECK (currency IN ('OWO','MTC')),
                        reward BIGINT NOT NULL CHECK (reward > 0), conditions TEXT NOT NULL DEFAULT '{}',
                        max_uses BIGINT, used_count BIGINT NOT NULL DEFAULT 0, active BOOLEAN NOT NULL DEFAULT TRUE,
                        created_by TEXT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_reward_code_uses (
                        code TEXT NOT NULL REFERENCES web_reward_codes(code), user_id TEXT NOT NULL,
                        currency TEXT NOT NULL, reward BIGINT NOT NULL, used_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (code,user_id)
                    )
                """)
                cursor.execute("SELECT currency,reward,conditions,max_uses,used_count,active FROM web_reward_codes WHERE code=?", (code_value,))
                row = cursor.fetchone()
                if not row or not row[5]:
                    return jsonify({"ok": False, "message": "コードが見つからないか、無効だよ。"}), 404
                currency, reward, conditions, max_uses, used_count, active = row
                cursor.execute("SELECT 1 FROM web_reward_code_uses WHERE code=? AND user_id=?", (code_value,uid))
                if cursor.fetchone():
                    return jsonify({"ok": False, "message": "このコードは既に使用済みだよ。"}), 409
                if max_uses is not None and int(used_count) >= int(max_uses):
                    return jsonify({"ok": False, "message": "このコードは利用上限に達しているよ。"}), 409
                condition_data = conditions if isinstance(conditions, dict) else {}
                min_deposit = int(condition_data.get("min_owo_deposit") or 0)
                if min_deposit:
                    cursor.execute("SELECT COALESCE(SUM(amount),0) FROM web_owo_transactions WHERE user_id=? AND kind='deposit'", (uid,))
                    deposited = int(cursor.fetchone()[0] or 0)
                    if deposited < min_deposit:
                        return jsonify({"ok": False, "message": f"累計OWO入金 {min_deposit:,} 以上が必要だよ。"}), 403
                if currency == "OWO":
                    cursor.execute("""
                        INSERT INTO web_owo_balances(user_id,balance,updated_at) VALUES (?,?,CURRENT_TIMESTAMP)
                        ON CONFLICT(user_id) DO UPDATE SET balance=web_owo_balances.balance+EXCLUDED.balance,updated_at=CURRENT_TIMESTAMP
                        RETURNING balance
                    """, (uid,int(reward)))
                    new_score = int(cursor.fetchone()[0])
                else:
                    _ensure_json_table(cursor)
                    cursor.execute("""
                        INSERT INTO bot_json_data(data_key,payload,updated_at)
                        VALUES (?,json_object(?,?),CURRENT_TIMESTAMP)
                        ON CONFLICT(data_key) DO UPDATE SET
                        payload=json_set(COALESCE(bot_json_data.payload,'{}'),'$.' || json_quote(?),
                          COALESCE((json_extract(bot_json_data.payload, '$.' || json_quote(?))),0)+?),
                        updated_at=CURRENT_TIMESTAMP
                        RETURNING payload
                    """, (SCORE_DATA_KEY,uid,int(reward),uid,uid,int(reward),uid))
                    new_score = int(cursor.fetchone()[0].get(uid, 0) or 0)
                cursor.execute("INSERT INTO web_reward_code_uses(code,user_id,currency,reward) VALUES (?,?,?,?)", (code_value,uid,currency,int(reward)))
                cursor.execute("UPDATE web_reward_codes SET used_count=used_count+1 WHERE code=?", (code_value,))
        return jsonify({"ok": True,"message": f"{int(reward):,} {currency} を受け取ったよ！","currency":currency,"reward":int(reward),"balance":new_score})
    except Exception:
        app.logger.exception("Reward code redemption failed")
        return jsonify({"ok": False,"message":"引き換えに失敗したよ。少し待ってから試してね。"}), 503


@app.route("/")
def home():
    response = send_from_directory(str(WEB_DIR), "index.html", max_age=0, conditional=False)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.route("/health")
def health():
    return jsonify({"ok": True})


@app.route("/login")
def web_login():
    if not web_oauth_configured():
        return "Discordログインの環境変数が未設定です。RenderのEnvironmentを確認してください。", 503
    # OAuth stateは署名付き・有効期限付きトークンにしてCookie依存を避ける。
    # iOSアプリ内ブラウザ等でセッションCookieが引き継がれなくても検証できる。
    state = URLSafeTimedSerializer(app.secret_key, salt="mbot-discord-oauth-state").dumps(
        secrets.token_urlsafe(32)
    )
    params = {
        "client_id": DISCORD_CLIENT_ID,
        "redirect_uri": DISCORD_REDIRECT_URI,
        "response_type": "code",
        "scope": "identify",
        "state": state,
        "prompt": "consent",
    }
    return redirect("https://discord.com/oauth2/authorize?" + urlencode(params))


@app.route("/callback")
def web_callback():
    if not web_oauth_configured():
        return "Discordログインの環境変数が未設定です。", 503
    if request.args.get("error"):
        return redirect("/?login=cancelled")
    received_state = request.args.get("state", "")
    try:
        if not received_state:
            raise BadSignature("missing state")
        URLSafeTimedSerializer(
            app.secret_key, salt="mbot-discord-oauth-state"
        ).loads(received_state, max_age=600)
    except (BadSignature, SignatureExpired):
        return "OAuth state validation failed. ログイン画面からもう一度やり直してください。", 400
    code = request.args.get("code")
    if not code:
        return "認証コードがありません。", 400
    try:
        token_data = web_discord_request(
            "https://discord.com/api/oauth2/token",
            {
                "client_id": DISCORD_CLIENT_ID,
                "client_secret": DISCORD_CLIENT_SECRET,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": DISCORD_REDIRECT_URI,
            },
        )
        user = web_discord_request("https://discord.com/api/users/@me", access_token=token_data["access_token"])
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


@app.route("/api/presence", methods=["POST"])
def web_api_presence():
    return jsonify({"online": web_update_presence()})


@app.route("/api/presence/users", methods=["GET"])
def web_api_presence_users():
    user = session.get("user")
    if not web_is_owner(user):
        return jsonify({"error": "forbidden"}), 403

    web_update_presence()
    now = datetime.now(timezone.utc).timestamp()
    cutoff = now - WEB_PRESENCE_WINDOW_SECONDS
    with WEB_PRESENCE_LOCK:
        online_users = []
        for record in WEB_PRESENCE_SESSIONS.values():
            seen_at = record.get("seen_at", 0) if isinstance(record, dict) else record
            if seen_at < cutoff:
                continue
            if isinstance(record, dict):
                online_users.append({
                    "display_name": record.get("display_name") or "ゲスト",
                    "username": record.get("username") or "",
                    "avatar": record.get("avatar"),
                    "authenticated": bool(record.get("authenticated")),
                })
            else:
                online_users.append({
                    "display_name": "ゲスト",
                    "username": "",
                    "avatar": None,
                    "authenticated": False,
                })
        online_users.sort(key=lambda item: (not item["authenticated"], item["display_name"].lower()))
    return jsonify({"online": len(online_users), "users": online_users})


@app.route('/api/owner/visitors', methods=['GET'])
def web_api_owner_visitors():
    if not web_is_owner(session.get('user')): return jsonify({'error': 'forbidden'}), 403
    if not TURSO_DATABASE_URL: return jsonify({'error': 'database_unavailable'}), 503
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('''CREATE TABLE IF NOT EXISTS web_visit_sessions (session_id TEXT PRIMARY KEY, user_id TEXT NOT NULL, username TEXT, display_name TEXT NOT NULL, avatar TEXT, first_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, last_seen TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
                cursor.execute("""
                    SELECT session.user_id,
                           (SELECT latest.display_name FROM web_visit_sessions AS latest
                            WHERE latest.user_id=session.user_id ORDER BY latest.last_seen DESC LIMIT 1),
                           (SELECT latest.username FROM web_visit_sessions AS latest
                            WHERE latest.user_id=session.user_id ORDER BY latest.last_seen DESC LIMIT 1),
                           (SELECT latest.avatar FROM web_visit_sessions AS latest
                            WHERE latest.user_id=session.user_id ORDER BY latest.last_seen DESC LIMIT 1),
                           COUNT(*), MIN(session.first_seen), MAX(session.last_seen)
                    FROM web_visit_sessions AS session
                    GROUP BY session.user_id
                    ORDER BY MAX(session.last_seen) DESC
                    LIMIT 500
                """)
                rows = cursor.fetchall()
        visitors = [{'user_id': r[0], 'display_name': r[1], 'username': r[2], 'avatar': r[3], 'visits': r[4], 'first_seen': to_isoformat(r[5]), 'last_seen': to_isoformat(r[6])} for r in rows]
        return jsonify({'ok': True, 'visitors': visitors})
    except Exception:
        app.logger.exception('Could not load owner visitor history')
        return jsonify({'error': 'visitor_history_unavailable'}), 503

def web_slot_ensure_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_videoslot_state (
            user_id TEXT PRIMARY KEY,
            free_games INTEGER NOT NULL DEFAULT 0,
            cheese_cells TEXT NOT NULL DEFAULT '[]',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    ensure_column(cursor, "web_videoslot_state", "cheese_cells TEXT NOT NULL DEFAULT '[]'")
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_videoslot_pending (
            token_id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL,
            stake BIGINT NOT NULL,
            payout BIGINT NOT NULL,
            board TEXT NOT NULL,
            rare_count INTEGER NOT NULL,
            free_games_awarded INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            settled_at TEXT
        )
    """)


@app.route("/api/videoslot/start", methods=["POST"])
def web_videoslot_start():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required", "message": "Discord連携でログインしてね。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    payload = request.get_json(silent=True) or {}
    try:
        stake = int(payload.get("stake", 0))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_stake"}), 400
    if stake != 250:
        return jsonify({"error": "invalid_stake", "message": "現在のBETは250 score固定です。"}), 400
    is_free_spin = payload.get("free_spin") is True
    user_id = str(user["id"])
    symbols = ["S1", "S2", "S3", "S4", "S5", "S6", "S7"]
    rare_symbol = "RARE_CHIGYU_TRIO"
    cheese_symbol = "CHEESE"
    # 確定出目はサーバー側で生成。各マスは20%でGOD(S8)、残り80%は通常7種から均等抽選。
    board = [
        [("S8" if secrets.randbelow(5) == 0 else secrets.choice(symbols)) for _ in range(3)]
        for _ in range(5)
    ]
    rare_count = sum(symbol in (rare_symbol, "S8") for lane in board for symbol in lane)
    paylines = [
        [1,1,1,1,1], [0,0,0,0,0], [2,2,2,2,2],
        [0,1,2,1,0], [2,1,0,1,2], [1,0,0,0,1],
        [1,2,2,2,1], [0,0,1,2,2], [2,2,1,0,0], [1,2,1,0,1]
    ]
    # Reduced video-slot payouts: 3/4/5 matching symbols pay 1x/2x/3x the symbol value.
    # Maximum per line is now 12x instead of 60x.
    symbol_payout = {"S1":1, "S2":1, "S3":2, "S4":2, "S5":3, "S6":4, "S7":4}
    hits = []
    total_multiplier = 0
    for line_index, rows in enumerate(paylines, 1):
        first = board[0][rows[0]]
        if first in (rare_symbol, cheese_symbol, "S8"):
            continue
        count = 1
        for col in range(1, 5):
            if board[col][rows[col]] != first:
                break
            count += 1
        if count >= 3:
            multiplier = symbol_payout.get(first, 1) * (1 if count == 3 else 2 if count == 4 else 3)
            total_multiplier += multiplier
            hits.append({"line": line_index, "symbol": first, "count": count, "multiplier": multiplier, "rows": rows})
    payout = total_multiplier * stake
    awarded = rare_count if (not is_free_spin and rare_count >= 3) else 0
    token_id = secrets.token_urlsafe(32)
    try:
        with WEB_SCORE_LOCK:
            with connect() as connection:
                with connection.cursor() as cursor:
                    _ensure_json_table(cursor)
                    web_slot_ensure_tables(cursor)
                    cursor.execute(
                        "INSERT INTO bot_json_data (data_key, payload, updated_at) VALUES (?, '{}', CURRENT_TIMESTAMP) ON CONFLICT (data_key) DO NOTHING",
                        (SCORE_DATA_KEY,)
                    )
                    cursor.execute(
                        "INSERT INTO web_videoslot_state (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
                        (user_id,)
                    )
                    cursor.execute(
                        "SELECT COALESCE((json_extract(payload, '$.' || json_quote(?))), ?) FROM bot_json_data WHERE data_key = ?",
                        (user_id, STARTING_SCORE, SCORE_DATA_KEY)
                    )
                    before = int(cursor.fetchone()[0])
                    cursor.execute("SELECT free_games, cheese_cells FROM web_videoslot_state WHERE user_id = ?", (user_id,))
                    state_row = cursor.fetchone()
                    free_games = int(state_row[0])
                    cheese_cells = list(state_row[1] or [])
                    cheese_cells = [bool(cheese_cells[i]) if i < len(cheese_cells) else False for i in range(15)]
                    if is_free_spin:
                        for idx, collected in enumerate(cheese_cells):
                            if collected:
                                board[idx // 3][idx % 3] = cheese_symbol
                        if sum(cheese_cells) < 15 and secrets.randbelow(5) == 0:
                            empty = [idx for idx, collected in enumerate(cheese_cells) if not collected]
                            if empty:
                                chosen = secrets.choice(empty)
                                cheese_cells[chosen] = True
                                board[chosen // 3][chosen % 3] = cheese_symbol
                    cursor.execute("UPDATE web_videoslot_state SET cheese_cells=? WHERE user_id=?", (json.dumps(cheese_cells), user_id))
                    if is_free_spin:
                        if free_games < 1:
                            return jsonify({"error": "no_free_games", "message": "FREE GAMEの残り回数がないよ。"}), 400
                        free_games -= 1
                        after_debit = before
                    else:
                        if before < stake:
                            return jsonify({"error": "insufficient_score", "balance": before, "message": "残高が足りないよ。"}), 400
                        after_debit = before - stake
                        cursor.execute(
                            "UPDATE bot_json_data SET payload = json_set(payload, '$.' || json_quote(?), ?), updated_at = CURRENT_TIMESTAMP WHERE data_key = ?",
                            (user_id, after_debit, SCORE_DATA_KEY)
                        )
                    free_games += awarded
                    cursor.execute(
                        "UPDATE web_videoslot_state SET free_games = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id = ?",
                        (free_games, user_id)
                    )
                    cursor.execute(
                        """INSERT INTO web_videoslot_pending
                           (token_id,user_id,stake,payout,board,rare_count,free_games_awarded)
                           VALUES (?,?,?,?,?,?,?)""",
                        (token_id, user_id, 0 if is_free_spin else stake, payout,
                         json.dumps(board), rare_count, awarded)
                    )
        return jsonify({
            "ok": True, "token": token_id, "board": board, "hits": hits,
            "payout": payout, "stake": 0 if is_free_spin else stake,
            "balance": after_debit, "free_games": free_games,
            "rare_count": rare_count, "free_games_awarded": awarded,
            "cheese_cells": cheese_cells
        })
    except Exception:
        app.logger.exception("Video slot start failed")
        return jsonify({"error": "videoslot_unavailable", "message": "スロットを開始できませんでした。"}), 503



@app.route("/api/videoslot/jpc", methods=["POST"])
def web_videoslot_jpc():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required", "message": "Discord連携でログインしてね。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed"}), 403
    user_id = str(user["id"])
    symbols = ["BOWL50", "BOWL30", "BOWL75", "SPICY", "SWEET", "MINI", "MISS"]
    multipliers = {"BOWL50": 50, "BOWL30": 30, "BOWL75": 75,
                   "SPICY": 100, "SWEET": 75, "MINI": 50}
    board = [[secrets.choice(symbols) for _ in range(3)] for _ in range(3)]
    winning_rows = []
    payout = 0
    for row_index, row in enumerate(board):
        if row[0] == row[1] == row[2] and row[0] in multipliers:
            payout += 250 * multipliers[row[0]]
            winning_rows.append({"row": row_index + 1, "symbol": row[0], "multiplier": multipliers[row[0]]})
    try:
        with WEB_SCORE_LOCK:
            with connect() as connection:
                with connection.cursor() as cursor:
                    _ensure_json_table(cursor)
                    web_slot_ensure_tables(cursor)
                    cursor.execute(
                        "INSERT INTO web_videoslot_state (user_id) VALUES (?) ON CONFLICT (user_id) DO NOTHING",
                        (user_id,)
                    )
                    cursor.execute(
                        "SELECT cheese_cells FROM web_videoslot_state WHERE user_id=?",
                        (user_id,)
                    )
                    state = cursor.fetchone()
                    cheese_cells = list(state[0] or []) if state else []
                    cheese_cells = [bool(cheese_cells[i]) if i < len(cheese_cells) else False for i in range(15)]
                    if not all(cheese_cells):
                        return jsonify({"error": "jpc_not_ready", "message": "チーズ15/15が必要です。"}), 409
                    cursor.execute(
                        "UPDATE web_videoslot_state SET cheese_cells='[]', updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                        (user_id,)
                    )
                    cursor.execute(
                        "SELECT COALESCE((json_extract(payload, '$.' || json_quote(?))), 0) FROM bot_json_data WHERE data_key=?",
                        (user_id, SCORE_DATA_KEY)
                    )
                    score_row = cursor.fetchone()
                    before = int(score_row[0] or 0) if score_row else 0
                    after = before + payout
                    if payout:
                        cursor.execute(
                            "UPDATE bot_json_data SET payload=json_set(payload, '$.' || json_quote(?), ?), updated_at=CURRENT_TIMESTAMP WHERE data_key=?",
                            (user_id, after, SCORE_DATA_KEY)
                        )
        if payout:
            record_coin({"type": "web_videoslot_jpc", "user_id": user_id, "stake": 0,
                         "payout": payout, "before": before, "after": after,
                         "net_change": payout, "source": "web"})
        schedule_web_coin_log(user, "ビデオスロット", "JPC配当" if payout > 0 else "JPC不当選",
                              payout, before, after,
                              "JPC 3×3 / 配当: {:,} score".format(payout), payout=int(payout))
        return jsonify({"ok": True, "board": board, "winning_rows": winning_rows,
                        "payout": payout, "balance": after})
    except Exception:
        app.logger.exception("Video slot JPC failed")
        return jsonify({"error": "videoslot_jpc_unavailable", "message": "JPCを精算できませんでした。"}), 503


@app.route("/api/videoslot/settle", methods=["POST"])
def web_videoslot_settle():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed"}), 403
    payload = request.get_json(silent=True) or {}
    token_id = str(payload.get("token", ""))
    if not token_id or len(token_id) > 128:
        return jsonify({"error": "invalid_token"}), 400
    user_id = str(user["id"])
    try:
        with WEB_SCORE_LOCK:
            with connect() as connection:
                with connection.cursor() as cursor:
                    _ensure_json_table(cursor)
                    web_slot_ensure_tables(cursor)
                    cursor.execute(
                        "SELECT stake,payout,rare_count,free_games_awarded,status FROM web_videoslot_pending WHERE token_id=? AND user_id=?",
                        (token_id, user_id)
                    )
                    pending = cursor.fetchone()
                    if not pending:
                        return jsonify({"error": "pending_not_found"}), 404
                    stake, payout, rare_count, awarded, status_value = pending
                    if status_value != "pending":
                        return jsonify({"error": "already_settled"}), 409
                    cursor.execute(
                        "SELECT COALESCE((json_extract(payload, '$.' || json_quote(?))), 0) FROM bot_json_data WHERE data_key=?",
                        (user_id, SCORE_DATA_KEY)
                    )
                    row = cursor.fetchone()
                    before = int(row[0] or 0) if row else 0
                    payout, vip_cashback, is_vip = web_vip_adjust_settlement(user_id, int(stake), int(payout))
                    after = before + int(payout) + vip_cashback
                    cursor.execute(
                        "UPDATE bot_json_data SET payload=json_set(payload, '$.' || json_quote(?), ?), updated_at=CURRENT_TIMESTAMP WHERE data_key=?",
                        (user_id, after, SCORE_DATA_KEY)
                    )
                    cursor.execute(
                        "UPDATE web_videoslot_pending SET status='settled', settled_at=CURRENT_TIMESTAMP WHERE token_id=?",
                        (token_id,)
                    )
                    cursor.execute("SELECT free_games FROM web_videoslot_state WHERE user_id=?", (user_id,))
                    state_row = cursor.fetchone()
                    free_games = int(state_row[0]) if state_row else 0
        score_before_spin = before + int(stake)
        net_change = after - score_before_spin
        record_coin({
            "type": "web_videoslot", "user_id": user_id, "stake": int(stake),
            "payout": int(payout), "vip_cashback": vip_cashback, "is_vip": is_vip, "before": score_before_spin,
            "net_change": net_change, "rare_count": int(rare_count), "source": "web"
        })
        schedule_web_coin_log(
            user, "ビデオスロット", "WIN" if net_change > 0 else "LOSS",
            net_change, score_before_spin, after,
            f"BET: {int(stake):,} score / WIN: {int(payout):,} score / VIP還元: {vip_cashback:,} score / 純利益: {net_change:+,} score / トリオ: {int(rare_count)}個",
            payout=int(payout)
        )
        return jsonify({"ok": True, "balance": after, "payout": int(payout),
                        "stake": int(stake), "net_change": net_change,
                        "free_games": free_games, "rare_count": int(rare_count), "vip_cashback": vip_cashback, "is_vip": is_vip})
    except Exception:
        app.logger.exception("Video slot settlement failed")
        return jsonify({"error": "videoslot_settlement_unavailable"}), 503


@app.route("/api/me")
def web_api_me():
    user = session.get("user")
    if not user:
        return jsonify({"authenticated": False}), 200
    if not session.get("web_csrf_token"):
        session["web_csrf_token"] = secrets.token_urlsafe(32)

    # Keep the lobby's critical request lean: one database connection and
    # only the score/profile preferences needed for the first paint.
    response = {
        "authenticated": True,
        "user": user,
        "csrf_token": session["web_csrf_token"],
        "is_owner": web_is_owner(user),
        # VIP role verification calls Discord's API and is intentionally
        # deferred to game actions, where VIP status is actually required.
        "is_vip": False,
        "language": "en",
        "balance": None,
        "owo_balance": 0,
        "error": None,
        "slot_free_games": 0,
    }
    if not TURSO_DATABASE_URL:
        response["error"] = "database_unavailable"
        return jsonify(response), 200

    try:
        uid = str(user["id"])
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key = ?",
                    (uid, SCORE_DATA_KEY),
                )
                row = cursor.fetchone()
                try:
                    response["balance"] = int(row[0]) if row and row[0] is not None else 0
                except (TypeError, ValueError):
                    response["balance"] = 0

                # These are optional display values; read them on the same
                # connection so the lobby does not pay for extra handshakes.
                try:
                    cursor.execute(
                        "SELECT balance FROM web_owo_balances WHERE user_id = ?",
                        (uid,),
                    )
                    owo_row = cursor.fetchone()
                    response["owo_balance"] = int(owo_row[0]) if owo_row else 0
                except Exception:
                    app.logger.exception("Could not read optional OWO balance")
                    response["owo_balance"] = 0

                try:
                    # Create and migrate the preference table before the first
                    # authenticated lobby read. Fresh Turso databases may not
                    # have reached the preferences settings endpoint yet.
                    cursor.execute("""
                        CREATE TABLE IF NOT EXISTS web_user_preferences (
                            user_id TEXT PRIMARY KEY,
                            language TEXT NOT NULL DEFAULT 'en',
                            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                        )
                    """)
                    ensure_column(cursor, "web_user_preferences", "theme TEXT NOT NULL DEFAULT 'dark'")
                    ensure_column(cursor, "web_user_preferences", "currency TEXT NOT NULL DEFAULT '
                    pref_row = cursor.fetchone()
                    if pref_row:
                        response["language"] = pref_row[0] if pref_row[0] in ("ja", "en") else "en"
                        response["theme"] = pref_row[1] if pref_row[1] in ("dark", "light") else "dark"
                        response["currency"] = pref_row[2] if pref_row[2] in ("$", "OWO") else "$"
                    else:
                        response.update({"language": "en", "theme": "dark", "currency": "$"})
                except Exception:
                    app.logger.exception("Could not read web preferences")
                    response.update({"language": "en", "theme": "dark", "currency": "$"})
    except Exception:
        app.logger.exception("Could not read shared balance")
        response["error"] = "balance_unavailable"
        return jsonify(response), 200

    return jsonify(response), 200


def web_poker_cards():
    ranks = '23456789TJQKA'
    suits = ['♠', '♥', '♦', '♣']
    deck = [r + suit for suit in suits for r in ranks]
    random.shuffle(deck)
    return deck

def web_poker_rank(cards):
    values = {'2':2,'3':3,'4':4,'5':5,'6':6,'7':7,'8':8,'9':9,'T':10,'J':11,'Q':12,'K':13,'A':14}
    best = (0,)
    for hand in itertools.combinations(cards, 5):
        nums = sorted([values[c[0]] for c in hand], reverse=True)
        counts = {n: nums.count(n) for n in set(nums)}
        groups = sorted(((cnt,n) for n,cnt in counts.items()), reverse=True)
        flush = len({c[1] for c in hand}) == 1
        uniq = sorted(set(nums), reverse=True)
        straight = 0
        if len(uniq) == 5 and uniq[0] - uniq[-1] == 4: straight = uniq[0]
        elif uniq == [14,5,4,3,2]: straight = 5
        if flush and straight: score = (8, straight)
        elif groups[0][0] == 4: score = (7, groups[0][1], groups[1][1])
        elif groups[0][0] == 3 and groups[1][0] == 2: score = (6, groups[0][1], groups[1][1])
        elif flush: score = (5, *nums)
        elif straight: score = (4, straight)
        elif groups[0][0] == 3: score = (3, groups[0][1], *sorted([n for n in nums if n != groups[0][1]], reverse=True))
        elif groups[0][0] == 2 and groups[1][0] == 2: score = (2, max(groups[0][1],groups[1][1]), min(groups[0][1],groups[1][1]), groups[2][1])
        elif groups[0][0] == 2: score = (1, groups[0][1], *sorted([n for n in nums if n != groups[0][1]], reverse=True))
        else: score = (0, *nums)
        if score > best: best = score
    return best

POKER_HAND_NAMES = ['ハイカード','ワンペア','ツーペア','スリーカード','ストレート','フラッシュ','フルハウス','フォーカード','ストレートフラッシュ']

def web_poker_state(cursor, uid):
    cursor.execute('SELECT state FROM web_poker_games WHERE user_id = ?', (uid,))
    row = cursor.fetchone()
    if not row: return None
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])

def web_poker_save(cursor, uid, state):
    cursor.execute('INSERT INTO web_poker_games (user_id, state, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT (user_id) DO UPDATE SET state = EXCLUDED.state, updated_at = CURRENT_TIMESTAMP', (uid, json.dumps(state, ensure_ascii=False)))

def web_poker_public(state):
    return {'ok':True,'phase':state['phase'],'stage':state['stage'],'pot':state['pot'],'community':state['community'],'hand':state['players'][0]['cards'],'players':[{'name':p['name'],'stack':p['stack'],'cards':p['cards'] if p.get('reveal') else ['🂠','🂠'],'folded':p['folded'],'is_user':i==0} for i,p in enumerate(state['players'])],'to_call':max(0,state['current_bet']-state['players'][0]['round_bet']),'message':state.get('message',''),'result':state.get('result'),'balance':state.get('balance')}

def web_poker_advance(state):
    players=state['players']; user=players[0]
    if user['folded']:
        winner=random.choice([p for p in players[1:] if not p['folded']])
        winner['stack'] += state['pot']; state['message']=winner['name']+' wins the pot.'; state['phase']='finished'; state['result']={'winner':winner['name'],'hand':'フォールド勝ち','payout':state['pot']}; return
    live=[p for p in players if not p['folded']]
    for npc in live[1:]:
        if npc['stack'] <= 0: continue
        strength=web_poker_rank(npc['cards']+state['community']) if len(state['community'])>=3 else random.random()
        if random.random()<0.12 and state['current_bet']>npc['round_bet']:
            npc['folded']=True
        else:
            due=max(0,state['current_bet']-npc['round_bet']); pay=min(due,npc['stack']); npc['stack']-=pay; npc['round_bet']+=pay; state['pot']+=pay
    if len([p for p in players if not p['folded']])==1:
        winner=next(p for p in players if not p['folded']); winner['stack'] += state['pot']; winner['reveal']=True
        state['phase']='finished'; state['result']={'winner':winner['name'],'hand':'フォールド勝ち','payout':state['pot']}; state['message']=winner['name']+' の勝ち'; return
    if state['stage']=='preflop': state['community'] += state['deck'][:3]; del state['deck'][:3]; state['stage']='flop'
    elif state['stage']=='flop': state['community'].append(state['deck'].pop(0)); state['stage']='turn'
    elif state['stage']=='turn': state['community'].append(state['deck'].pop(0)); state['stage']='river'
    else:
        contenders=[(web_poker_rank(p['cards']+state['community']),p) for p in players if not p['folded']]
        best=max(x[0] for x in contenders); winners=[p for score,p in contenders if score==best]; share=state['pot']//len(winners)
        for score,p in contenders: p['reveal']=True
        for p in winners: p['stack']+=share
        state['phase']='finished'; state['result']={'winner':', '.join(p['name'] for p in winners),'hand':POKER_HAND_NAMES[best[0]],'payout':share*len(winners)}; state['message']='ショーダウン！ '+state['result']['winner']+' の勝ち'; return
    state['current_bet']=0
    for p in players: p['round_bet']=0
    state['message']={'flop':'フロップ','turn':'ターン','river':'リバー'}[state['stage']]+' に進んだよ'

@app.route('/api/poker/start', methods=['POST'])
def web_api_poker_start():
    user=session.get('user')
    if not isinstance(user,dict) or not user.get('id'): return jsonify({'error':'login_required'}),401
    csrf=session.get('web_csrf_token'); supplied=request.headers.get('X-CSRF-Token','')
    if not csrf or not supplied or not secrets.compare_digest(csrf,supplied): return jsonify({'error':'csrf_failed'}),403
    data=request.get_json(silent=True) or {}; buyin=data.get('buyin')
    if not isinstance(buyin,int) or buyin not in (10,50,100,500): return jsonify({'error':'invalid_buyin','message':'チップ額を選んでね'}),400
    uid=str(user['id'])
    try:
        score=get_score(uid)
        if score < buyin: return jsonify({'error':'insufficient_score','message':'スコアが足りないよ','balance':score}),400
        deck=web_poker_cards(); players=[{'name':user.get('display_name') or 'YOU','cards':[deck.pop(),deck.pop()],'stack':buyin,'round_bet':0,'folded':False,'reveal':True}]
        for n in range(1,6): players.append({'name':'NPC '+str(n),'cards':[deck.pop(),deck.pop()],'stack':buyin,'round_bet':0,'folded':False,'reveal':False})
        state={'phase':'playing','stage':'preflop','deck':deck,'community':[],'players':players,'pot':0,'current_bet':0,'message':'ゲーム開始！アクションを選んでね','result':None,'balance':score-buyin,'buyin':buyin}
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE IF NOT EXISTS web_poker_games (user_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key = ?",(uid,str(SCORES_FILE)))
                row=cursor.fetchone(); current=int(row[0]) if row and row[0] is not None else 0
                if current<buyin: return jsonify({'error':'insufficient_score','message':'スコアが足りないよ','balance':current}),400
                cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",(uid,current-buyin,str(SCORES_FILE)))
                web_poker_save(cursor,uid,state)
        record_coin({
            "type": "web_poker_start", "user_id": uid, "stake": buyin,
            "before": score, "after": score - buyin, "net_change": -buyin,
            "source": "web",
        })
        schedule_web_coin_log(
            user, "ポーカー", "ゲーム開始・参加費", -buyin, score, score - buyin,
            f"参加費: {buyin:,} score"
        )
        return jsonify(web_poker_public(state))
    except Exception:
        app.logger.exception('Poker game start failed'); return jsonify({'error':'poker_start_failed'}),503

@app.route('/api/poker/state')
def web_api_poker_state():
    user=session.get('user')
    if not isinstance(user,dict) or not user.get('id'): return jsonify({'error':'login_required'}),401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE IF NOT EXISTS web_poker_games (user_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                state=web_poker_state(cursor,str(user['id']))
        if not state: return jsonify({'error':'no_game'}),404
        return jsonify(web_poker_public(state))
    except Exception:
        app.logger.exception('Poker state read failed'); return jsonify({'error':'poker_state_failed'}),503

@app.route('/api/poker/action', methods=['POST'])
def web_api_poker_action():
    user=session.get('user')
    if not isinstance(user,dict) or not user.get('id'): return jsonify({'error':'login_required'}),401
    csrf=session.get('web_csrf_token'); supplied=request.headers.get('X-CSRF-Token','')
    if not csrf or not supplied or not secrets.compare_digest(csrf,supplied): return jsonify({'error':'csrf_failed'}),403
    data=request.get_json(silent=True) or {}; action=data.get('action'); amount=data.get('amount',0); uid=str(user['id'])
    if action not in ('FOLD','CHECK','CALL','RAISE'): return jsonify({'error':'invalid_action'}),400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE IF NOT EXISTS web_poker_games (user_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                state=web_poker_state(cursor,uid)
                if not state or state['phase']!='playing': return jsonify({'error':'no_active_game'}),400
                player=state['players'][0]; due=max(0,state['current_bet']-player['round_bet'])
                if action=='CHECK' and due>0: return jsonify({'error':'cannot_check','message':'ベットがあるのでCHECKできないよ'}),400
                if action=='CALL':
                    pay=min(due,player['stack']); player['stack']-=pay; player['round_bet']+=pay; state['pot']+=pay
                elif action=='RAISE':
                    if not isinstance(amount,int) or amount not in (10,50,100,500): return jsonify({'error':'invalid_raise','message':'レイズ額を選んでね'}),400
                    pay=min(player['stack'],due+amount); player['stack']-=pay; player['round_bet']+=pay; state['pot']+=pay; state['current_bet']=player['round_bet']
                elif action=='FOLD': player['folded']=True
                web_poker_advance(state)
                if state['phase']=='finished':
                    payout=next((p['stack'] for p in state['players'] if p['name']==player['name']),0)
                    payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, int(state.get('buyin', 0)), payout)
                    score_before_payout = int(state.get('balance', 0))
                    payout_total = payout + vip_cashback
                    cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),(COALESCE((json_extract(payload, '$.' || json_quote(?))),0)+?)),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",(uid,uid,payout_total,str(SCORES_FILE)))
                    state['balance']+=payout_total
                web_poker_save(cursor,uid,state)
        if state['phase']=='finished':
            score_after_payout = int(state.get('balance', 0))
            net_change = score_after_payout - score_before_payout - int(state.get("buyin", 0))
            record_coin({
                "type": "web_poker_settle", "user_id": uid, "payout": int(payout), "vip_cashback": int(vip_cashback), "is_vip": is_vip,
                "before": score_before_payout, "after": score_after_payout,
                "net_change": net_change, "source": "web",
                "result": state.get('result'),
            })
            result = state.get('result') or {}
            schedule_web_coin_log(
                user, "ポーカー", "ゲーム精算・払い戻し", net_change,
                score_before_payout, score_after_payout,
                f"払い戻し: {int(payout):,} score / VIP還元: {int(vip_cashback):,} score / 勝者: {result.get('winner', '不明')} / 役: {result.get('hand', '不明')} / 最終増減: {net_change:+,} score",
                payout=int(payout)
            )
        return jsonify(web_poker_public(state))
    except Exception:
        app.logger.exception('Poker action failed'); return jsonify({'error':'poker_action_failed'}),503

POKER_MATCH_WAIT_SECONDS = 10
POKER_QUEUE_STALE_SECONDS = 45

def web_poker_ensure_queue(cursor):
    cursor.execute("CREATE TABLE IF NOT EXISTS web_poker_queue (user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, avatar TEXT, status TEXT NOT NULL DEFAULT 'waiting', room_id TEXT, joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("CREATE INDEX IF NOT EXISTS web_poker_queue_status_joined_idx ON web_poker_queue (status, joined_at)")

@app.route("/api/poker/join", methods=["POST"])
def web_api_poker_join():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"): return jsonify({"error": "login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied): return jsonify({"error": "csrf_failed"}), 403
    if not TURSO_DATABASE_URL: return jsonify({"error": "database_unavailable"}), 503
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_poker_ensure_queue(cursor)
                cursor.execute("DELETE FROM web_poker_queue WHERE status = 'waiting' AND joined_at < datetime('now', '-' || ? || ' seconds')", (POKER_QUEUE_STALE_SECONDS,))
                cursor.execute("SELECT status, room_id FROM web_poker_queue WHERE user_id = ?", (uid,))
                own = cursor.fetchone()
                if own and own[0] == 'matched' and own[1]: return jsonify({"ok": True, "state": "matched", "room_id": own[1], "opponent": "human"})
                cursor.execute("SELECT user_id FROM web_poker_queue WHERE status = 'waiting' AND user_id <> ? ORDER BY joined_at ASC LIMIT 1", (uid,))
                other = cursor.fetchone()
                if other:
                    room = secrets.token_urlsafe(9)
                    cursor.execute("UPDATE web_poker_queue SET status = 'matched', room_id = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id IN (?, ?)", (room, uid, other[0]))
                    return jsonify({"ok": True, "state": "matched", "room_id": room, "opponent": "human"})
                cursor.execute("INSERT INTO web_poker_queue (user_id, display_name, avatar, status, room_id, joined_at, updated_at) VALUES (?, ?, ?, 'waiting', NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) ON CONFLICT (user_id) DO UPDATE SET display_name = EXCLUDED.display_name, avatar = EXCLUDED.avatar, status = 'waiting', room_id = NULL, joined_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP", (uid, user.get("display_name") or user.get("username") or "Player", user.get("avatar")))
        return jsonify({"ok": True, "state": "waiting", "wait_seconds": POKER_MATCH_WAIT_SECONDS})
    except Exception:
        app.logger.exception("Poker matchmaking join failed")
        return jsonify({"error": "matchmaking_unavailable"}), 503

@app.route("/api/poker/status")
def web_api_poker_status():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"): return jsonify({"error": "login_required"}), 401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_poker_ensure_queue(cursor)
                cursor.execute("SELECT status, room_id, joined_at FROM web_poker_queue WHERE user_id = ?", (str(user["id"]),))
                row = cursor.fetchone()
                if not row: return jsonify({"ok": True, "state": "idle"})
                status, room, joined = row
                if status == 'waiting' and (datetime.now(timezone.utc) - joined).total_seconds() >= POKER_MATCH_WAIT_SECONDS:
                    cursor.execute("UPDATE web_poker_queue SET status = 'npc', updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND status = 'waiting'", (str(user["id"]),))
                    status = 'npc'
        if status == 'matched': return jsonify({"ok": True, "state": "matched", "room_id": room, "opponent": "human"})
        if status == 'npc': return jsonify({"ok": True, "state": "npc", "opponents": 5})
        return jsonify({"ok": True, "state": status})
    except Exception:
        app.logger.exception("Poker matchmaking status failed")
        return jsonify({"error": "matchmaking_unavailable"}), 503

@app.route("/api/poker/leave", methods=["POST"])
def web_api_poker_leave():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"): return jsonify({"error": "login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied): return jsonify({"error": "csrf_failed"}), 403
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_poker_ensure_queue(cursor)
                cursor.execute("DELETE FROM web_poker_queue WHERE user_id = ? AND status = 'waiting'", (str(user["id"]),))
        return jsonify({"ok": True})
    except Exception:
        app.logger.exception("Poker matchmaking leave failed")
        return jsonify({"error": "matchmaking_unavailable"}), 503


# ==================================================
# Web Blackjack: Turso共有スコアを使う1人用BJ
# ==================================================
def web_bj_draw(deck):
    return deck.pop()

def web_bj_value(cards):
    total = 0
    aces = 0
    for card in cards:
        rank = card["rank"]
        if rank == "A":
            total += 11
            aces += 1
        elif rank in ("J", "Q", "K"):
            total += 10
        else:
            total += int(rank)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total

def web_bj_new_deck():
    ranks = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
    suits = ["♠", "♥", "♦", "♣"]
    deck = [{"rank": r, "suit": s} for s in suits for r in ranks]
    random.shuffle(deck)
    return deck

def web_bj_public(state):
    return {
        "ok": True, "round_id": state.get("round_id"), "phase": state["phase"], "bet": state["bet"],
        "player": state["player"], "dealer": ([state["dealer"][0], {"hidden": True}] if state["phase"] == "playing" and len(state["dealer"]) > 1 else state["dealer"]),
        "dealer_hidden": state["phase"] == "playing",
        "player_total": web_bj_value(state["player"]),
        "dealer_total": None if state["phase"] == "playing" else web_bj_value(state["dealer"]),
        "message": state.get("message", ""), "result": state.get("result"),
        "balance": state.get("balance"), "deck_remaining": len(state.get("deck", [])),
        "discard_count": len(state.get("discard", [])),
        "player_hands": state.get("hands", [state["player"]]),
        "hand_bets": state.get("hand_bets", [state["bet"]]),
        "active_hand": state.get("active_hand", 0),
        "hand_done": state.get("hand_done", [False])
    }

def web_bj_get_state(cursor, uid):
    cursor.execute("SELECT state FROM web_blackjack_games WHERE user_id=?", (uid,))
    row = cursor.fetchone()
    if not row:
        return None
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])

def web_bj_save(cursor, uid, state):
    cursor.execute("""
        INSERT INTO web_blackjack_games (user_id,state,updated_at)
        VALUES (?,?,CURRENT_TIMESTAMP)
        ON CONFLICT (user_id) DO UPDATE SET state=EXCLUDED.state,updated_at=CURRENT_TIMESTAMP
    """, (uid, json.dumps(state, ensure_ascii=False)))

def web_bj_settle(cursor, uid, state, outcome):
    if not state.get("cards_discarded"):
        discard = state.setdefault("discard", [])
        hands = state.get("hands") or [state.get("player", [])]
        for hand in hands:
            discard.extend(hand)
        discard.extend(state.get("dealer", []))
        state["cards_discarded"] = True
    payout = 0
    if outcome == "win":
        payout = state["bet"] * 2
    elif outcome == "blackjack":
        payout = state["bet"] * 5 // 2
    elif outcome == "push":
        payout = state["bet"]
    payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, int(state.get("bet", 0)), payout)
    currency = state.get("currency", "OWO")
    current = bj_room_score(cursor, uid, currency)
    after = current + payout + vip_cashback
    bj_room_set_score(cursor, uid, after, currency)
    state["balance"] = after
    state["phase"] = "finished"
    state["result"] = {"outcome": outcome, "payout": payout, "vip_cashback": vip_cashback, "is_vip": is_vip, "net": payout + vip_cashback - state["bet"]}
    web_bj_save(cursor, uid, state)

@app.route("/api/blackjack/wager", methods=["POST"])
def web_api_blackjack_wager():
    """Debit a placed 3D Blackjack chip immediately from the shared in-game score."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    payload = request.get_json(silent=True) or {}
    amount = payload.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount not in (5, 25, 100, 500, 1000, 5000, 10000):
        return jsonify({"error":"invalid_wager","message":"チップ額が正しくありません。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                score = excavation_read_score(cursor, uid, "OWO", lock=True)
                if score < amount:
                    return jsonify({"error":"insufficient_balance","message":"残高が足りません。","balance":score}), 400
                after = score - amount
                excavation_write_score(cursor, uid, "OWO", after)
        return jsonify({"ok":True,"balance":after,"deducted":amount,"currency":"OWO"})
    except Exception:
        app.logger.exception("3D Blackjack chip wager failed")
        return jsonify({"error":"wager_unavailable","message":"チップを賭けられませんでした。"}), 503


@app.route("/api/blackjack/start", methods=["POST"])
def web_api_blackjack_start():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    bet = data.get("bet")
    table_id = str(data.get("table_id", "standard-1"))
    table_limits = {
        "beginner-1": 100, "beginner-2": 250, "beginner-3": 500,
        "standard-1": 1000, "standard-2": 5000, "standard-3": 10000,
        "high-1": 50000, "high-2": 250000, "high-3": 100000000, "3d-test": 100000000,
    }
    table_max = table_limits.get(table_id)
    if table_max is None:
        return jsonify({"error":"invalid_table","message":"テーブルを選び直してね。"}), 400
    if table_id.startswith("high-"):
        try:
            if not web_member_has_blackjack_vip(user["id"]):
                return jsonify({"error":"vip_required","message":"HIGH TABLEは指定サーバーのVIPロール所持者限定です。"}), 403
        except (HTTPError, URLError, TimeoutError, ValueError):
            app.logger.exception("Could not verify Blackjack VIP role")
            return jsonify({"error":"vip_check_unavailable","message":"VIP確認に失敗しました。少し時間をおいて再試行してください。"}), 503
    if isinstance(bet, bool) or not isinstance(bet, int) or bet < 5 or bet > table_max:
        return jsonify({"error":"invalid_bet","message":f"このテーブルのBET上限は{table_max:,}スコアだよ。"}), 400
    uid = str(user["id"])
    try:
        player = []
        dealer = []
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                previous = web_bj_get_state(cursor, uid)
                # A disconnected browser can leave the legacy per-user round marked
                # as playing forever. Void that abandoned round as a push (refund the
                # original stake) so it cannot block the shared online table flow.
                if previous and previous.get("phase") == "playing":
                    web_bj_settle(cursor, uid, previous, "push")
                deck = list(previous.get("deck", [])) if previous else web_bj_new_deck()
                discard = list(previous.get("discard", [])) if previous else []
                if previous and not previous.get("cards_discarded"):
                    discard.extend(previous.get("player", []))
                    discard.extend(previous.get("dealer", []))
                if len(deck) < 15:
                    deck.extend(discard)
                    random.shuffle(deck)
                    discard = []
                player = [web_bj_draw(deck), web_bj_draw(deck)]
                dealer = [web_bj_draw(deck), web_bj_draw(deck)]
                state = {"round_id":secrets.token_hex(12),"phase":"playing","bet":bet,"table_id":table_id,"deck":deck,"discard":discard,"player":player,"dealer":dealer,
                         "message":"HIT・STAND・DOUBLEを選んでね。","result":None}
                currency = "OWO"
                score = bj_room_score(cursor, uid, currency)
                if score < bet:
                    return jsonify({"error":"insufficient_score","message":"OWOスコアが足りないよ。","balance":score}), 400
                after = score - bet
                bj_room_set_score(cursor, uid, after, currency)
                state["currency"] = currency
                state["balance"] = after
                if web_bj_value(player) == 21 or web_bj_value(dealer) == 21:
                    outcome = "push" if web_bj_value(player) == web_bj_value(dealer) else ("blackjack" if web_bj_value(player) == 21 else "lose")
                    web_bj_settle(cursor, uid, state, outcome)
                    state["message"] = {"push":"引き分け。賭けチップを返却したよ。","blackjack":"ブラックジャック！","lose":"ディーラーのブラックジャック。"}[outcome]
                else:
                    web_bj_save(cursor, uid, state)
        return jsonify(web_bj_public(state))
    except Exception:
        app.logger.exception("Blackjack start failed")
        return jsonify({"error":"blackjack_unavailable","message":"BJを開始できませんでした。"}), 503

@app.route("/api/blackjack/settle", methods=["POST"])
def web_api_blackjack_settle():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    player_total = data.get("player_total")
    dealer_total = data.get("dealer_total")
    if not round_id or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 100 for v in (player_total, dealer_total)):
        return jsonify({"error":"invalid_settlement","message":"精算データが正しくありません。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state = web_bj_get_state(cursor, uid)
                if not state or state.get("round_id") != round_id:
                    return jsonify({"error":"round_not_found","message":"対象ラウンドが見つかりません。"}), 409
                if state.get("phase") == "playing":
                    if player_total > 21 or (dealer_total <= 21 and player_total < dealer_total):
                        outcome = "lose"
                    elif player_total == dealer_total:
                        outcome = "push"
                    else:
                        outcome = "win"
                    web_bj_settle(cursor, uid, state, outcome)
                elif state.get("phase") != "finished":
                    return jsonify({"error":"round_not_active","message":"このラウンドは精算できません。"}), 409
        result = web_bj_public(state)
        result["round_id"] = round_id
        return jsonify(result)
    except Exception:
        app.logger.exception("Blackjack settlement failed")
        return jsonify({"error":"blackjack_settlement_failed","message":"ゲームを精算できませんでした。"}), 503


@app.route("/api/blackjack/state")
def web_api_blackjack_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required"}), 401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_get_state(cursor, str(user["id"]))
        if not state:
            return jsonify({"error":"no_game"}), 404
        return jsonify(web_bj_public(state))
    except Exception:
        app.logger.exception("Blackjack state failed")
        return jsonify({"error":"blackjack_state_failed"}), 503

@app.route("/api/blackjack/action", methods=["POST"])
def web_api_blackjack_action():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    action = (request.get_json(silent=True) or {}).get("action")
    if action not in ("HIT", "STAND", "DOUBLE", "SPLIT"):
        return jsonify({"error":"invalid_action"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_get_state(cursor, uid)
                if not state or state["phase"] != "playing":
                    return jsonify({"error":"no_active_game","message":"進行中のゲームがないよ。"}), 400
                hands = state.setdefault("hands", [state["player"]])
                bets = state.setdefault("hand_bets", [state["bet"]])
                done = state.setdefault("hand_done", [False] * len(hands))
                active = int(state.setdefault("active_hand", 0))
                if action == "SPLIT":
                    hand = hands[active]
                    if len(hands) != 1 or len(hand) != 2 or hand[0]["rank"] != hand[1]["rank"]:
                        return jsonify({"error":"split_unavailable","message":"同じ数字の2枚が最初の手札にあるときだけスプリットできるよ。"}), 400
                    extra = bets[active]
                    cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?", (uid, str(SCORES_FILE)))
                    row = cursor.fetchone()
                    score = int(row[0]) if row and row[0] is not None else 0
                    if score < extra:
                        return jsonify({"error":"insufficient_score","message":"スプリット分の残高が足りないよ。","balance":score}), 400
                    after = score - extra
                    cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?", (uid, after, str(SCORES_FILE)))
                    state["balance"] = after
                    first, second = hand
                    hands = [[first, web_bj_draw(state["deck"])], [second, web_bj_draw(state["deck"])]]
                    bets = [extra, extra]
                    done = [False, False]
                    state["hands"], state["hand_bets"], state["hand_done"], state["active_hand"] = hands, bets, done, 0
                    state["bet"] = sum(bets)
                    state["player"] = hands[0]
                    state["message"] = "スプリット！1枚目の手札をプレイしてね。"
                else:
                    if active >= len(hands) or done[active]:
                        return jsonify({"error":"hand_complete","message":"この手札は終了しているよ。"}), 400
                    hand = hands[active]
                    if action == "DOUBLE":
                        if len(hand) != 2:
                            return jsonify({"error":"double_unavailable","message":"DOUBLEは各手札の最初の2枚のときだけ使えるよ。"}), 400
                        extra = bets[active]
                        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?", (uid, str(SCORES_FILE)))
                        row = cursor.fetchone()
                        score = int(row[0]) if row and row[0] is not None else 0
                        if score < extra:
                            return jsonify({"error":"insufficient_score","message":"DOUBLE分の残高が足りないよ。","balance":score}), 400
                        after = score - extra
                        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?", (uid, after, str(SCORES_FILE)))
                        state["balance"] = after
                        bets[active] += extra
                        hand.append(web_bj_draw(state["deck"]))
                        done[active] = True
                    elif action == "HIT":
                        hand.append(web_bj_draw(state["deck"]))
                        if web_bj_value(hand) >= 21:
                            done[active] = True
                    elif action == "STAND":
                        done[active] = True
                    state["hands"], state["hand_bets"], state["hand_done"] = hands, bets, done
                    next_hand = next((i for i, is_done in enumerate(done) if not is_done), None)
                    if next_hand is not None:
                        state["active_hand"] = next_hand
                        state["player"] = hands[next_hand]
                        state["bet"] = sum(bets)
                        state["message"] = f"{next_hand + 1}枚目の手札をプレイしてね。"
                    else:
                        while web_bj_value(state["dealer"]) < 17:
                            state["dealer"].append(web_bj_draw(state["deck"]))
                        dealer_total = web_bj_value(state["dealer"])
                        outcomes, payout = [], 0
                        for player_hand, hand_bet in zip(hands, bets):
                            total = web_bj_value(player_hand)
                            if total > 21:
                                outcome, hand_payout = "lose", 0
                            elif dealer_total > 21 or total > dealer_total:
                                outcome, hand_payout = "win", hand_bet * 2
                            elif total == dealer_total:
                                outcome, hand_payout = "push", hand_bet
                            else:
                                outcome, hand_payout = "lose", 0
                            outcomes.append({"outcome":outcome,"payout":hand_payout,"bet":hand_bet})
                            payout += hand_payout
                        payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, sum(bets), payout)
                        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?", (uid, str(SCORES_FILE)))
                        row = cursor.fetchone()
                        score = int(row[0]) if row and row[0] is not None else 0
                        after = score + payout + vip_cashback
                        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?", (uid, after, str(SCORES_FILE)))
                        state["balance"] = after
                        state["phase"] = "finished"
                        state["result"] = {"outcome":"win" if any(x["outcome"]=="win" for x in outcomes) else ("push" if all(x["outcome"]=="push" for x in outcomes) else "lose"),"payout":payout,"vip_cashback":vip_cashback,"is_vip":is_vip,"net":payout+vip_cashback-sum(bets),"hands":outcomes}
                        state["message"] = "2つの手札の勝敗が決まったよ。" if len(hands)>1 else {"win":"勝ち！","push":"引き分け。","lose":"ディーラーの勝ち。"}[state["result"]["outcome"]]
                        state["bet"] = sum(bets)
                    state["hands"], state["hand_bets"], state["hand_done"] = hands, bets, done
                    state["player"] = hands[state.get("active_hand", 0)] if state["phase"] == "playing" else hands[0]
                web_bj_save(cursor, uid, state)
        result = web_bj_public(state)
        result["player_hands"] = state.get("hands", [state["player"]])
        result["hand_bets"] = state.get("hand_bets", [state["bet"]])
        result["active_hand"] = state.get("active_hand", 0)
        result["hand_done"] = state.get("hand_done", [False])
        return jsonify(result)
    except Exception:
        app.logger.exception("Blackjack action failed")
        return jsonify({"error":"blackjack_action_failed","message":"操作を処理できませんでした。"}), 503




# Shared blackjack table seating (5 seats per table).
def web_bj_room_read(cursor, table_id):
    cursor.execute("SELECT state FROM web_blackjack_rooms WHERE table_id=?", (table_id,))
    row = cursor.fetchone()
    if not row:
        return {"table_id": table_id, "phase": "waiting", "seats": [], "queue": [], "updated_at": None}
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])

def web_bj_room_save(cursor, table_id, state):
    cursor.execute("""
        INSERT INTO web_blackjack_rooms(table_id,state,updated_at)
        VALUES(?,?,CURRENT_TIMESTAMP)
        ON CONFLICT(table_id) DO UPDATE SET state=EXCLUDED.state,updated_at=CURRENT_TIMESTAMP
    """, (table_id, json.dumps(state, ensure_ascii=False)))

def web_bj_room_public(state, uid=None):
    seats = state.get("seats", [])
    return {
        "ok": True, "table_id": state.get("table_id"),
        "phase": state.get("phase", "waiting"),
        "seat_count": len(seats), "seat_limit": 5,
        "my_seat": next((i + 1 for i, seat in enumerate(seats) if seat.get("user_id") == uid), None),
        "seats": [{"seat": i + 1, "user_id": s.get("user_id"),
                   "name": s.get("name", "PLAYER"), "status": s.get("status", "seated")}
                  for i, s in enumerate(seats)],
        "queue_count": len(state.get("queue", []))
    }

def web_bj_room_auth(require_csrf=False):
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return None, (jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401)
    if require_csrf:
        csrf = session.get("web_csrf_token")
        supplied = request.headers.get("X-CSRF-Token", "")
        if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
            return None, (jsonify({"error":"csrf_failed"}), 403)
    return user, None

@app.route("/api/blackjack/room")
def web_api_blackjack_room():
    user, error = web_bj_room_auth()
    if error: return error
    table_id = str(request.args.get("table_id", "standard-1"))
    allowed = {"beginner-1","beginner-2","beginner-3","standard-1","standard-2","standard-3","high-1","high-2","high-3","3d-test"}
    if table_id not in allowed: return jsonify({"error":"invalid_table"}), 400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_room_read(cursor, table_id)
                bj_room_evict_idle_players(state)
                web_bj_room_save(cursor, table_id, state)
        return jsonify(web_bj_room_public(state, str(user["id"])))
    except Exception:
        app.logger.exception("Blackjack room read failed")
        return jsonify({"error":"room_unavailable","message":"テーブル情報を取得できませんでした。"}), 503

@app.route("/api/blackjack/join", methods=["POST"])
def web_api_blackjack_join():
    user, error = web_bj_room_auth(True)
    if error: return error
    data = request.get_json(silent=True) or {}
    table_id = str(data.get("table_id", "standard-1"))
    allowed = {"beginner-1","beginner-2","beginner-3","standard-1","standard-2","standard-3","high-1","high-2","high-3","3d-test"}
    if table_id not in allowed: return jsonify({"error":"invalid_table"}), 400
    if table_id.startswith("high-"):
        try:
            if not web_member_has_blackjack_vip(user["id"]):
                return jsonify({"error":"vip_required","message":"HIGH TABLEはVIP限定です。"}), 403
        except (HTTPError, URLError, TimeoutError, ValueError):
            app.logger.exception("Blackjack VIP check failed")
            return jsonify({"error":"vip_check_unavailable","message":"VIP確認に失敗しました。"}), 503
    uid = str(user["id"])
    name = str(user.get("global_name") or user.get("username") or "PLAYER")[:32]
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                cursor.execute("INSERT INTO web_blackjack_rooms(table_id,state) VALUES(?,?) ON CONFLICT(table_id) DO NOTHING",
                               (table_id, json.dumps({"table_id":table_id,"phase":"waiting","seats":[],"queue":[]})))
                state = web_bj_room_read(cursor, table_id)
                bj_room_evict_idle_players(state)
                seats = state.setdefault("seats", [])
                queue = state.setdefault("queue", [])

                # A finished round becomes the next lobby only when someone requests PLAY.
                if state.get("phase") == "finished":
                    # Give players who queued during the completed round first access
                    # to the next round, then retain previous seated players in free seats.
                    queued_ids = set()
                    next_seats = []
                    for queued in queue:
                        qid = str(queued.get("user_id"))
                        if qid and qid not in queued_ids and len(next_seats) < BJ_ROOM_MAX_PLAYERS:
                            queued_ids.add(qid)
                            next_seats.append({"user_id":qid,"name":queued.get("name","PLAYER"),
                                               "status":"seated","bet":0,"hands":[],"hand_bets":[],
                                               "hand_done":[],"active_hand":0,"result":None,"payout":0})
                    for old_player in seats:
                        oid = str(old_player.get("user_id"))
                        if oid and oid not in queued_ids and len(next_seats) < BJ_ROOM_MAX_PLAYERS:
                            next_seats.append(old_player)
                    state["seats"] = seats = next_seats
                    state["queue"] = queue = [q for q in queue if str(q.get("user_id")) not in queued_ids]
                    state["phase"] = "waiting"
                    state["results"] = []
                    state["dealer"] = []
                    state["deck"] = []
                    state["deadline"] = None
                    state["settled"] = False
                    state["turn_index"] = 0
                    state["message"] = "次のラウンドの参加受付中"
                    for old_player in seats:
                        old_player.update({"status":"seated","bet":0,"hands":[],"hand_bets":[],
                                           "hand_done":[],"active_hand":0,"result":None,"payout":0})

                # Promote queued PLAY requests into any vacant seats before admitting new users.
                while queue and len(seats) < BJ_ROOM_MAX_PLAYERS:
                    queued = queue.pop(0)
                    if not any(x.get("user_id") == queued.get("user_id") for x in seats):
                        seats.append({"user_id":str(queued["user_id"]),"name":queued.get("name","PLAYER"),
                                      "status":"seated","bet":0,"hands":[],"hand_bets":[],
                                      "hand_done":[],"active_hand":0,"result":None,"payout":0})

                if any(x.get("user_id") == uid for x in seats):
                    pass
                elif any(x.get("user_id") == uid for x in queue):
                    pass
                elif state.get("phase") == "playing":
                    queue.append({"user_id":uid,"name":name,"status":"next_round",
                                  "joined_at":datetime.now(timezone.utc).timestamp()})
                elif len(seats) < BJ_ROOM_MAX_PLAYERS:
                    seats.append({"user_id":uid,"name":name,"status":"seated","bet":0,
                                  "hands":[],"hand_bets":[],"hand_done":[],"active_hand":0,
                                  "joined_at":datetime.now(timezone.utc).timestamp()})
                    if state.get("phase") == "betting":
                        # A new player joining during the solo 5-second grace period
                        # reopens the normal 15-second shared BET window.
                        state["deadline"] = (datetime.now(timezone.utc) + timedelta(seconds=BJ_BET_WINDOW_SECONDS)).timestamp()
                        state["message"] = "新しい参加者が入りました。BET受付中"
                else:
                    return jsonify({"error":"table_full","message":"このテーブルは満席です。"}), 409

                web_bj_room_save(cursor, table_id, state)
        return jsonify(web_bj_room_public(state, uid))
    except Exception:
        app.logger.exception("Blackjack join failed")
        return jsonify({"error":"join_failed","message":"席を確保できませんでした。"}), 503

@app.route("/api/blackjack/leave", methods=["POST"])
def web_api_blackjack_leave():
    user, error = web_bj_room_auth(True)
    if error: return error
    data = request.get_json(silent=True) or {}
    table_id = str(data.get("table_id", "standard-1"))
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_room_read(cursor, table_id)
                if state.get("phase") == "playing":
                    return jsonify({"error":"round_active","message":"ラウンド中は席を離れられません。"}), 409
                state["seats"] = [s for s in state.get("seats", []) if s.get("user_id") != uid]
                state["queue"] = [s for s in state.get("queue", []) if s.get("user_id") != uid]
                while state.get("queue") and len(state.get("seats", [])) < 5:
                    queued = state["queue"].pop(0)
                    state["seats"].append({"user_id":queued["user_id"],"name":queued.get("name","PLAYER"),
                                           "status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],"active_hand":0})
                web_bj_room_save(cursor, table_id, state)
        return jsonify(web_bj_room_public(state, uid))
    except Exception:
        app.logger.exception("Blackjack leave failed")
        return jsonify({"error":"leave_failed"}), 503




# ==================================================
# Shared multiplayer Blackjack room engine
# ==================================================
BJ_TABLE_LIMITS = {
    "beginner-1": 100, "beginner-2": 250, "beginner-3": 500,
    "standard-1": 1000, "standard-2": 5000, "standard-3": 10000,
    "high-1": 50000, "high-2": 250000, "high-3": 100000000,
    "3d-test": 100000000,
}
BJ_ROOM_MAX_PLAYERS = 5
BJ_BET_WINDOW_SECONDS = 15
BJ_SOLO_BET_WINDOW_SECONDS = 10
BJ_TURN_SECONDS = 15

def bj_room_default(table_id):
    return {"table_id": table_id, "phase": "waiting", "seats": [], "queue": [],
            "round_id": 0, "deck": [], "dealer": [], "turn_index": 0,
            "deadline": None, "message": "PLAYで席を確保してね", "results": []}

def bj_room_score(cursor, uid, currency="$"):
    if currency == "OWO":
        cursor.execute("INSERT INTO web_owo_balances (user_id, balance) VALUES (?, 0) ON CONFLICT (user_id) DO NOTHING", (str(uid),))
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (str(uid),))
    else:
        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?",
                       (str(uid), str(SCORES_FILE)))
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0

def bj_room_set_score(cursor, uid, value, currency="$"):
    if currency == "OWO":
        cursor.execute("UPDATE web_owo_balances SET balance=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                       (int(value), str(uid)))
    else:
        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",
                       (str(uid), int(value), str(SCORES_FILE)))

def bj_room_public(state, uid):
    seats = state.get("seats", [])
    me = next((p for p in seats if p.get("user_id") == uid), None)
    now = datetime.now(timezone.utc).timestamp()
    public_players = []
    for i, p in enumerate(seats):
        is_me = p.get("user_id") == uid
        hands = p.get("hands", [])
        public_players.append({
            "seat": i + 1, "user_id": p.get("user_id") if is_me else None,
            "name": p.get("name", "PLAYER"), "status": p.get("status", "seated"),
            "bet": int(p.get("bet") or 0), "has_bet": bool(p.get("bet")), "currency": p.get("currency", "$"),
            "is_turn": state.get("phase") == "playing" and p.get("status") == "playing" and not p.get("pending_action"),
            "hand_count": len(hands[0]) if hands else 0, "hands": hands,
            "hand_values": [web_bj_value(h) for h in hands],
            "active_hand": p.get("active_hand", 0) if is_me else None,
            "hand_done": p.get("hand_done", []) if is_me else [],
            "result": p.get("result") if is_me else None,
            "payout": p.get("payout") if is_me else None,
            "balance": p.get("balance") if is_me else None,
        })
    return {
        "ok": True, "table_id": state.get("table_id"), "round_id": int(state.get("round_id", 0)),
        "action_round": int(state.get("action_round", 0)), "phase": state.get("phase", "waiting"),
        "seat_count": len(seats), "seat_limit": BJ_ROOM_MAX_PLAYERS,
        "my_seat": next((i + 1 for i,p in enumerate(seats) if p.get("user_id")==uid), None),
        "my_queue": any(q.get("user_id")==uid for q in state.get("queue", [])),
        "queue_count": len(state.get("queue", [])),
        "queue": [{"name": q.get("name","PLAYER")} for q in state.get("queue", [])],
        "players": public_players,
        "seats": [{"seat":i+1,"name":p.get("name","PLAYER"),"user_id":p.get("user_id") if p.get("user_id")==uid else None,"status":p.get("status","seated")} for i,p in enumerate(seats)],
        "dealer": ([state["dealer"][0], {"hidden": True}] if state.get("phase") == "playing" and len(state.get("dealer", [])) > 1 else state.get("dealer", [])),
        "dealer_hidden": state.get("phase") == "playing",
        "dealer_total": None if state.get("phase") == "playing" else (web_bj_value(state.get("dealer", [])) if state.get("dealer") else None),
        "current_turn": "全プレイヤー同時選択" if state.get("phase") == "playing" else None,
        "deadline": state.get("deadline"),
        "seconds_left": max(0, int(float(state.get("deadline") or now)-now)) if state.get("phase") == "playing" and state.get("deadline") else (max(0, int((state.get("deadline") or now)-now)) if state.get("deadline") else None),
        "bet_window_seconds": (BJ_SOLO_BET_WINDOW_SECONDS if len(seats) == 1 else BJ_BET_WINDOW_SECONDS) if state.get("phase") == "betting" else None,
        "message": state.get("message",""), "my_player": me,
        "my_turn": bool(me and state.get("phase")=="playing" and me.get("status")=="playing" and not me.get("pending_action")),
        "my_acted": bool(me and me.get("pending_action")),
        "results": state.get("results", []),
    }
def bj_room_ensure(cursor, table_id):
    cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("INSERT INTO web_blackjack_rooms(table_id,state) VALUES(?,?) ON CONFLICT(table_id) DO NOTHING",
                   (table_id, json.dumps(bj_room_default(table_id))))
    return web_bj_room_read(cursor, table_id)

BJ_IDLE_DEAL_SECONDS = 180

def bj_room_evict_idle_players(state):
    """Remove players who have occupied a seat for 3 minutes without submitting a BET/DEAL."""
    now = datetime.now(timezone.utc).timestamp()
    seats = state.setdefault("seats", [])
    queue = state.setdefault("queue", [])

    kept_seats = []
    removed = []
    for player in seats:
        if player.get("status", "seated") == "seated" and int(player.get("bet") or 0) < 5 and not player.get("hands"):
            joined_at = player.get("joined_at")
            if not joined_at:
                player["joined_at"] = now
                kept_seats.append(player)
                continue
            last_activity = float(player.get("last_activity_at") or joined_at)
            if now - last_activity >= BJ_IDLE_DEAL_SECONDS:
                removed.append(player.get("name", "PLAYER"))
                continue
        kept_seats.append(player)
    state["seats"] = seats = kept_seats

    kept_queue = []
    for player in queue:
        queued_at = player.get("joined_at") or player.get("queued_at")
        if not queued_at:
            player["joined_at"] = now
            kept_queue.append(player)
            continue
        if now - float(queued_at) >= BJ_IDLE_DEAL_SECONDS:
            continue
        kept_queue.append(player)
    state["queue"] = kept_queue

    while state["queue"] and len(seats) < BJ_ROOM_MAX_PLAYERS and state.get("phase") != "playing":
        queued = state["queue"].pop(0)
        seats.append({"user_id":str(queued["user_id"]),"name":queued.get("name","PLAYER"),
                      "status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],
                      "active_hand":0,"joined_at":queued.get("joined_at") or queued.get("queued_at") or now})

    if removed:
        state["message"] = "DEAL未操作のプレイヤーを3分経過で退出させました"
    return bool(removed)

def bj_room_finish_turn(state):
    """Finish one shared action window, then either open the next one or reveal the dealer."""
    now = datetime.now(timezone.utc).timestamp()
    seats = state["seats"]
    for p in seats:
        if p.get("status") != "playing":
            continue
        while p.get("active_hand", 0) < len(p.get("hands", [])) and p["hand_done"][p["active_hand"]]:
            p["active_hand"] += 1
        if p["active_hand"] >= len(p["hands"]):
            p["status"] = "done"
            p.pop("pending_action", None)
            p.pop("_balance_for_action", None)
    if any(p.get("status") == "playing" for p in seats):
        state["action_round"] = int(state.get("action_round", 0)) + 1
        state["deadline"] = now + BJ_TURN_SECONDS
        for p in seats:
            if p.get("status") == "playing":
                p.pop("pending_action", None)
                p.pop("_balance_for_action", None)
        state["message"] = "全プレイヤー同時に操作受付中"
        return
    # Reveal and play the dealer only after every player's hand is complete.
    while web_bj_value(state["dealer"]) < 17:
        state["dealer"].append(web_bj_draw(state["deck"]))
    dealer_total = web_bj_value(state["dealer"])
    results = []
    for p in seats:
        payout = 0
        outcomes = []
        for hand, bet in zip(p["hands"], p["hand_bets"]):
            total = web_bj_value(hand)
            natural = len(hand) == 2 and total == 21
            dealer_natural = len(state["dealer"]) == 2 and dealer_total == 21
            if natural and not dealer_natural: outcome, amount = "blackjack", bet * 5 // 2
            elif natural and dealer_natural: outcome, amount = "push", bet
            elif total > 21 or (dealer_total <= 21 and total < dealer_total): outcome, amount = "lose", 0
            elif total == dealer_total: outcome, amount = "push", bet
            else: outcome, amount = "win", bet * 2
            payout += amount
            outcomes.append({"outcome": outcome, "bet": bet, "payout": amount, "total": total})
        payout += int(p.get("side_bet_payout", 0))
        p["payout"], p["result"], p["status"] = payout, {"hands": outcomes, "side_bets": p.get("side_bet_results", {})}, "finished"
        p.pop("pending_action", None)
        p.pop("_balance_for_action", None)
        results.append({"name": p["name"], "outcomes": outcomes, "payout": payout})
    state["phase"], state["deadline"], state["results"] = "finished", None, results
    queue = state.setdefault("queue", [])
    while queue and len(state["seats"]) < BJ_ROOM_MAX_PLAYERS:
        queued = queue.pop(0)
        state["seats"].append({"user_id":queued["user_id"],"name":queued.get("name","PLAYER"),"status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],"active_hand":0})
    state["message"] = "ラウンド終了"
def bj_room_apply_action(state, p, action, automatic=False):
    hi = p["active_hand"]
    hand = p["hands"][hi]
    bet = p["hand_bets"][hi]
    if action == "HIT":
        hand.append(web_bj_draw(state["deck"]))
        if web_bj_value(hand) >= 21: p["hand_done"][hi] = True
    elif action == "STAND":
        p["hand_done"][hi] = True
    elif action == "DOUBLE":
        if len(hand) != 2: raise ValueError("DOUBLEは最初の2枚だけ使えるよ。")
        if not automatic:
            bal = bj_room_score_for_player(p)
            if bal < bet: raise ValueError("DOUBLE分のスコアが足りないよ。")
            p["balance"] = bal - bet
        p["hand_bets"][hi] += bet
        hand.append(web_bj_draw(state["deck"]))
        p["hand_done"][hi] = True
    elif action == "SPLIT":
        if len(hand) != 2 or hand[0]["rank"] != hand[1]["rank"] or len(p["hands"]) != 1:
            raise ValueError("同じ数字の2枚のときだけSPLITできるよ。")
        if not automatic:
            bal = bj_room_score_for_player(p)
            if bal < bet: raise ValueError("SPLIT分のスコアが足りないよ。")
            p["balance"] = bal - bet
        first, second = hand
        p["hands"] = [[first, web_bj_draw(state["deck"])], [second, web_bj_draw(state["deck"])]]
        p["hand_bets"] = [bet, bet]
        p["hand_done"] = [False, False]
        p["active_hand"] = 0
    else:
        raise ValueError("操作が無効です。")

def bj_room_score_for_player(p):
    return int(p.get("_balance_for_action", 0))

def bj_room_auto_action(state, p):
    if p.get("status") != "playing":
        return
    hi = int(p.get("active_hand", 0))
    if hi < len(p.get("hand_done", [])):
        p["hand_done"][hi] = True
    p.pop("pending_action", None)

def bj_room_process_action_round(cursor, state, timed_out=False):
    """Apply each player's submitted choice as one shared round; missing choices become STAND."""
    for p in state.get("seats", []):
        if p.get("status") != "playing":
            continue
        action = p.pop("pending_action", None)
        if action is None:
            if timed_out:
                hi = int(p.get("active_hand", 0))
                if hi < len(p.get("hand_done", [])):
                    p["hand_done"][hi] = True
        else:
            # DOUBLE/SPLIT extra score was already debited when the choice was submitted.
            bj_room_apply_action(state, p, action, automatic=True)
        p.pop("_balance_for_action", None)
    bj_room_finish_turn(state)

def bj_room_side_bet_result(player_hand, dealer_upcard, side_bets):
    """Settle Perfect Pairs and 21+3 side bets; multipliers include returned stake."""
    pp_bet = int((side_bets or {}).get("pp", 0))
    three_bet = int((side_bets or {}).get("three", 0))
    payout = 0
    results = {}
    if pp_bet:
        a, b = player_hand[0], player_hand[1]
        if a["rank"] == b["rank"]:
            if a["suit"] == b["suit"]:
                label, mult = "Perfect Pair", 30
            elif (a["suit"] in ("♥", "♦")) == (b["suit"] in ("♥", "♦")):
                label, mult = "Colored Pair", 10
            else:
                label, mult = "Mixed Pair", 5
            amount = pp_bet * mult
        else:
            label, mult, amount = "No Pair", 0, 0
        payout += amount
        results["pp"] = {"result": label, "multiplier": mult, "payout": amount}
    if three_bet:
        cards = [player_hand[0], player_hand[1], dealer_upcard]
        ranks = [c["rank"] for c in cards]
        suits = [c["suit"] for c in cards]
        rank_values = sorted(set(14 if r == "A" else {"J":11,"Q":12,"K":13}.get(r, int(r) if r.isdigit() else 0) for r in ranks))
        is_flush = len(set(suits)) == 1
        is_trips = len(set(ranks)) == 1
        is_straight = False
        if len(set(ranks)) == 3:
            vals = sorted(14 if r == "A" else {"J":11,"Q":12,"K":13}.get(r, int(r) if r.isdigit() else 0) for r in ranks)
            is_straight = vals == [2,3,14] or vals[2]-vals[0] == 2
        if is_trips and is_flush:
            label, mult = "Suited Trips", 100
        elif is_straight and is_flush:
            label, mult = "Straight Flush", 40
        elif is_trips:
            label, mult = "Three of a Kind", 30
        elif is_straight:
            label, mult = "Straight", 10
        elif is_flush:
            label, mult = "Flush", 5
        else:
            label, mult = "No Win", 0
        amount = three_bet * mult
        payout += amount
        results["three"] = {"result": label, "multiplier": mult, "payout": amount}
    return payout, results

def bj_room_advance_expired(cursor, state):
    now = datetime.now(timezone.utc).timestamp()
    if state.get("phase") == "betting":
        if not state.get("deadline") or now < float(state["deadline"]):
            return
        participants = [p for p in state["seats"] if int(p.get("bet") or 0) >= 5]
        removed_idle = []
        for player in state["seats"]:
            if int(player.get("bet") or 0) < 5 and not player.get("hands"):
                missed = int(player.get("missed_bet_rounds") or 0) + 1
                player["missed_bet_rounds"] = missed
                if missed >= 2:
                    removed_idle.append(player.get("name", "PLAYER"))
        state["seats"] = [
            p for p in state["seats"]
            if int(p.get("bet") or 0) >= 5 or int(p.get("missed_bet_rounds") or 0) < 2
        ]
        if not participants:
            state["phase"], state["deadline"] = "waiting", None
            state["message"] = (
                "BET未操作が続いたプレイヤーを参加キャンセル・退席させました。ロビーに戻ります。"
                if removed_idle else "BETがなかったためラウンドをキャンセルしました。BETをしない状態が2回続くと自動退席します。"
            )
            return
        # Keep first-time non-bettors seated for one more round; the second
        # consecutive missed BET removes them from the shared table.
        for p in participants:
            currency = p.get("currency", "$")
            score = bj_room_score(cursor, p["user_id"], currency)
            bet = int(p["bet"])
            side_bets = p.get("side_bets", {})
            total_bet = bet + int(side_bets.get("pp", 0)) + int(side_bets.get("three", 0))
            if score < total_bet:
                p["bet"], p["status"] = 0, "insufficient_score"
                continue
            bj_room_set_score(cursor, p["user_id"], score - total_bet, currency)
            p["balance"] = score - total_bet
        participants = [p for p in participants if int(p.get("bet") or 0) >= 5]
        state["seats"] = participants
        if not participants:
            state["phase"], state["deadline"], state["message"] = "waiting", None, "スコア不足のためラウンドを開始できませんでした"
            return
        state["deck"] = web_bj_new_deck()
        state["dealer"] = [web_bj_draw(state["deck"]), web_bj_draw(state["deck"])]
        now = datetime.now(timezone.utc).timestamp()
        for p in participants:
            p["hands"] = [[web_bj_draw(state["deck"]), web_bj_draw(state["deck"])]]
            p["hand_bets"] = [int(p["bet"])]
            side_payout, side_results = bj_room_side_bet_result(p["hands"][0], state["dealer"][0], p.get("side_bets", {}))
            p["side_bet_payout"], p["side_bet_results"] = side_payout, side_results
            p["hand_done"] = [web_bj_value(p["hands"][0]) >= 21]
            p["active_hand"] = 0
            p["status"] = "playing" if not p["hand_done"][0] else "done"
            p.pop("pending_action", None)
            if p["hand_done"][0]:
                p["active_hand"] = 1
        state["phase"], state["turn_index"], state["message"] = "playing", 0, "全プレイヤー同時に操作受付中"
        state["action_round"] = 0
        state["deadline"] = None
        bj_room_finish_turn(state)
        return
    if state.get("phase") == "playing":
        deadline = state.get("deadline")
        if deadline and now >= float(deadline):
            bj_room_process_action_round(cursor, state, timed_out=True)
def bj_room_settle_scores(cursor, state):
    for p in state.get("seats", []):
        uid = str(p["user_id"])
        currency = p.get("currency", "$")
        score = bj_room_score(cursor, uid, currency)
        payout = int(p.get("payout", 0))
        total_bet = sum(int(x) for x in p.get("hand_bets", []) or [p.get("bet", 0)]) + sum(int(x) for x in (p.get("side_bets") or {}).values())
        payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, total_bet, payout)
        after = score + payout + vip_cashback
        p["payout"], p["vip_cashback"], p["is_vip"] = payout, vip_cashback, is_vip
        bj_room_set_score(cursor, uid, after, currency)
        p["balance"] = after

        # Round-end win log: record only positive net results, once per settled round.
        net_win = payout + vip_cashback - total_bet
        if net_win > 0:
            schedule_web_coin_log(
                {
                    "id": uid,
                    "username": p.get("name") or uid,
                    "currency": currency,
                },
                "BLACKJACK",
                "WIN",
                net_win,
                score,
                after,
                details=f"BET: {total_bet:,} / PAYOUT: {payout:,}",
                payout=payout,
            )

@app.route("/api/blackjack/room/bet", methods=["POST"])
def web_api_blackjack_room_bet():
    user, error = web_bj_room_auth(True)
    if error: return error
    data = request.get_json(silent=True) or {}
    table_id = str(data.get("table_id","standard-1"))
    bet = data.get("bet")
    side_bets = data.get("side_bets") or {}
    pp_bet = side_bets.get("pp", 0) if isinstance(side_bets, dict) else 0
    three_bet = side_bets.get("three", 0) if isinstance(side_bets, dict) else 0
    currency = str(data.get("currency", "$")).strip().upper()
    # Normalize legacy UI labels to the canonical shared-score currency key.
    if currency in ("MTC", "MTC SCORE", "SCORE"):
        currency = "$"
    if currency not in ("$", "OWO"):
        return jsonify({"error":"invalid_currency","message":"通貨を選択し直してね。"}),400
    if table_id not in BJ_TABLE_LIMITS: return jsonify({"error":"invalid_table"}),400
    if isinstance(bet,bool) or not isinstance(bet,int) or bet < 5 or bet > BJ_TABLE_LIMITS[table_id]:
        return jsonify({"error":"invalid_bet","message":f'BETは5〜{BJ_TABLE_LIMITS[table_id]:,}スコアだよ。'}),400
    if any(isinstance(v,bool) or not isinstance(v,int) or v < 0 or v > BJ_TABLE_LIMITS[table_id] for v in (pp_bet, three_bet)):
        return jsonify({"error":"invalid_side_bet","message":"PP / 21+3 のBET額が不正です。"}),400
    uid = str(user["id"])
    if table_id.startswith("high-"):
        try:
            if not web_member_has_blackjack_vip(uid): return jsonify({"error":"vip_required","message":"HIGH TABLEはVIP限定です。"}),403
        except Exception:
            app.logger.exception("BJ VIP validation failed")
            return jsonify({"error":"vip_check_unavailable"}),503
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state = bj_room_ensure(cursor,table_id)
                bj_room_advance_expired(cursor,state)
                if state.get("phase") not in ("waiting","betting"):
                    return jsonify({"error":"round_active","message":"現在のラウンド終了後に参加できます。"}),409
                p = next((x for x in state["seats"] if x["user_id"]==uid),None)
                if not p:
                    if len(state["seats"]) >= BJ_ROOM_MAX_PLAYERS:
                        return jsonify({"error":"table_full","message":"このテーブルは満席です。"}),409
                    p = {"user_id":uid,"name":str(user.get("global_name") or user.get("username") or "PLAYER")[:32],
                         "status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],
                         "active_hand":0,"joined_at":datetime.now(timezone.utc).timestamp()}
                    state["seats"].append(p)
                if state["phase"] == "waiting":
                    state["phase"]="betting"
                    state["message"]="BET受付中"
                    wait_seconds = BJ_SOLO_BET_WINDOW_SECONDS if len(state["seats"]) == 1 else BJ_BET_WINDOW_SECONDS
                    state["deadline"]=(datetime.now(timezone.utc)+timedelta(seconds=wait_seconds)).timestamp()
                # Lock each player's bet after their first BET/DEAL submission.
                if int(p.get("bet") or 0) >= 5:
                    return jsonify({"error":"bet_locked","message":"BET送信済みのため、このラウンド中はBETを変更できません。"}),409
                total_initial_bet = bet + pp_bet + three_bet
                bal = bj_room_score(cursor,uid,currency)
                if bal < total_initial_bet: return jsonify({"error":"insufficient_score","message":("OWOスコア" if currency=="OWO" else "スコア")+"が足りないよ。"}),400
                p["bet"]=bet
                p["missed_bet_rounds"]=0
                p["last_activity_at"]=datetime.now(timezone.utc).timestamp()
                p["side_bets"]={"pp":pp_bet,"three":three_bet}
                p["side_bet_payout"]=0
                p["side_bet_results"]={}
                p["currency"]=currency
                p["name"]=str(user.get("global_name") or user.get("username") or p.get("name") or "PLAYER")[:32]
                p["balance"]=bal
                # A solo player pressing DEAL NOW starts immediately; otherwise the solo lobby
                # keeps a 10-second countdown for another participant to join.
                if len(state.get("seats", [])) == 1:
                    state["deadline"] = datetime.now(timezone.utc).timestamp()
                    bj_room_advance_expired(cursor, state)
                    if state.get("phase") == "finished" and not state.get("settled"):
                        bj_room_settle_scores(cursor, state)
                        state["settled"] = True
                web_bj_room_save(cursor,table_id,state)
        return jsonify(bj_room_public(state,uid))
    except Exception:
        app.logger.exception("BJ room bet failed")
        return jsonify({"error":"room_bet_failed"}),503

@app.route("/api/blackjack/room/action", methods=["POST"])
def web_api_blackjack_room_action():
    user, error = web_bj_room_auth(True)
    if error: return error
    data=request.get_json(silent=True) or {}
    table_id=str(data.get("table_id","standard-1"))
    action=str(data.get("action","")).upper()
    if table_id not in BJ_TABLE_LIMITS or action not in ("HIT","STAND","DOUBLE","SPLIT"):
        return jsonify({"error":"invalid_action"}),400
    uid=str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state=bj_room_ensure(cursor,table_id)
                bj_room_evict_idle_players(state)
                now=datetime.now(timezone.utc).timestamp()
                if state.get("phase")=="playing" and state.get("deadline") and now >= float(state["deadline"]):
                    bj_room_advance_expired(cursor,state)
                    if state.get("phase")=="finished" and not state.get("settled"):
                        bj_room_settle_scores(cursor,state)
                        state["settled"]=True
                    web_bj_room_save(cursor,table_id,state)
                    return jsonify({"error":"turn_expired","message":"15秒の全員共通の選択時間が終了しました。"}),409
                if state.get("phase")!="playing":
                    return jsonify({"error":"no_turn","message":"現在操作できるラウンドではありません。"}),409
                p=next((x for x in state["seats"] if x.get("user_id")==uid),None)
                if not p or p.get("status")!="playing":
                    return jsonify({"error":"hand_complete","message":"あなたの手札は終了しています。"}),409
                if p.get("pending_action"):
                    return jsonify({"error":"already_submitted","message":"この選択ラウンドでは送信済みです。"}),409
                active_hand = p["hands"][p["active_hand"]]
                if action == "DOUBLE" and len(active_hand) != 2:
                    return jsonify({"error":"action_unavailable","message":"DOUBLEは最初の2枚だけ使えるよ。"}),400
                if action == "SPLIT" and (len(active_hand) != 2 or active_hand[0]["rank"] != active_hand[1]["rank"] or len(p["hands"]) != 1):
                    return jsonify({"error":"action_unavailable","message":"同じ数字の2枚のときだけSPLITできるよ。"}),400
                if action in ("DOUBLE","SPLIT"):
                    currency=p.get("currency", "$")
                    bal=bj_room_score(cursor,uid,currency)
                    extra=int(p["hand_bets"][p["active_hand"]])
                    if bal<extra: return jsonify({"error":"insufficient_score","message":"追加スコアが足りないよ。"}),400
                    bj_room_set_score(cursor,uid,bal-extra,currency)
                    p["_balance_for_action"]=bal-extra
                    p["balance"]=bal-extra
                p["pending_action"]=action
                active_players=[x for x in state["seats"] if x.get("status")=="playing"]
                if active_players and all(x.get("pending_action") for x in active_players):
                    bj_room_process_action_round(cursor,state)
                if state.get("phase")=="finished" and not state.get("settled"):
                    bj_room_settle_scores(cursor,state)
                    state["settled"]=True
                web_bj_room_save(cursor,table_id,state)
        return jsonify(bj_room_public(state,uid))
    except Exception:
        app.logger.exception("BJ room action failed")
        return jsonify({"error":"room_action_failed"}),503

@app.route("/api/blackjack/room/state")
def web_api_blackjack_room_state():
    user,error=web_bj_room_auth()
    if error: return error
    table_id=str(request.args.get("table_id","standard-1"))
    if table_id not in BJ_TABLE_LIMITS: return jsonify({"error":"invalid_table"}),400
    uid=str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state=bj_room_ensure(cursor,table_id)
                bj_room_advance_expired(cursor,state)
                if state.get("phase")=="finished" and state.get("deadline") is not None:
                    state["deadline"]=None
                # When a deadline auto-play completes a round, settle every player's score.
                if state.get("phase")=="finished" and not state.get("settled"):
                    bj_room_settle_scores(cursor,state)
                    state["settled"]=True
                web_bj_room_save(cursor,table_id,state)
        return jsonify(bj_room_public(state,uid))
    except Exception:
        app.logger.exception("BJ room state failed")
        return jsonify({"error":"room_state_failed"}),503

@app.route("/api/blackjack/tables/status")
def web_api_blackjack_tables_status():
    user,error=web_bj_room_auth()
    if error:
        return error
    try:
        tables=[]
        with connect() as connection:
            with connection.cursor() as cursor:
                for table_id in BJ_TABLE_LIMITS:
                    state=bj_room_ensure(cursor,table_id)
                    bj_room_evict_idle_players(state)
                    bj_room_advance_expired(cursor,state)
                    if state.get("phase")=="finished" and not state.get("settled"):
                        bj_room_settle_scores(cursor,state)
                        state["settled"]=True
                    if state.get("phase")=="finished":
                        state["deadline"]=None
                    web_bj_room_save(cursor,table_id,state)
                    tables.append({
                        "table_id":table_id,
                        "players":len(state.get("seats",[])),
                        "limit":BJ_ROOM_MAX_PLAYERS,
                        "queue":len(state.get("queue",[])),
                        "phase":state.get("phase","waiting"),
                    })
        return jsonify({"ok":True,"tables":tables})
    except Exception:
        app.logger.exception("BJ table status failed")
        return jsonify({"error":"table_status_failed"}),503

@app.route("/blackjack/tables")
def web_blackjack_tables_page():
    return send_from_directory(str(WEB_DIR), "blackjack_tables.html")


@app.route("/blackjack")
def web_blackjack_page():
    return send_from_directory(str(WEB_DIR), "blackjack.html")


@app.route("/blackjack/3d")
def web_blackjack_3d_page():
    return send_from_directory(str(WEB_DIR), "blackjack_3d_table.html", max_age=0)

@app.route("/blackjack-assets/<path:filename>")
def web_blackjack_asset(filename):
    # Serve artwork stored in the web directory for the 3D blackjack scene.
    return send_from_directory(str(WEB_DIR), filename, conditional=True, max_age=3600)


@app.route("/poker")
@app.route("/poker.html")
def web_poker_page():
    return send_from_directory(str(WEB_DIR), "poker.html")


@app.route("/videoslot")
def web_videoslot_page():
    return send_from_directory(str(WEB_DIR), "videoslot.html")


@app.route("/cheeseslot")
@app.route("/cheeseslot.html")
def web_cheeseslot_page():
    response = send_from_directory(str(WEB_DIR), "cheeseslot.html", max_age=0, conditional=False)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.route("/api/videoslot/assets/<asset_key>")
def web_videoslot_asset_from_neon(asset_key):
    # 公開URLは.png、Tursoの既存保存キーは.webpのまま参照する。
    storage_key = VIDEOSLOT_ASSET_ALIASES.get(asset_key, asset_key)
    if (asset_key not in VIDEOSLOT_ASSET_KEYS and asset_key not in VIDEOSLOT_ASSET_ALIASES) or not TURSO_DATABASE_URL:
        return jsonify({"error": "asset_not_found"}), 404
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT content_type, asset_data FROM web_videoslot_assets WHERE asset_key=?",
                    (storage_key,)
                )
                row = cursor.fetchone()
        if not row:
            return jsonify({"error": "asset_not_found", "asset": storage_key}), 404
        asset_data = bytes(row[1])
        content_type = row[0]
        # 実データの形式を最終判定し、拡張子や古いDBのMIME値に依存しない。
        if asset_key != "scene_background.mp4":
            if asset_data.startswith(b"\x89PNG\r\n\x1a\n"):
                content_type = "image/png"
            elif asset_data.startswith(b"RIFF") and asset_data[8:12] == b"WEBP":
                content_type = "image/webp"
            elif asset_data.startswith(b"\xff\xd8\xff"):
                content_type = "image/jpeg"
            elif asset_data.startswith((b"GIF87a", b"GIF89a")):
                content_type = "image/gif"
        if asset_key == "scene_background.mp4":
            return send_file(BytesIO(asset_data), mimetype=content_type, conditional=True, max_age=3600, download_name=asset_key)
        response = Response(asset_data, mimetype=content_type)
        response.headers["Cache-Control"] = "public, max-age=3600"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    except Exception as error:
        print(f"[VIDEOSLOT ASSET READ ERROR] {asset_key}: {error}")
        return jsonify({"error": "asset_unavailable"}), 503


@app.route("/669BCB45-CA31-4F1A-8670-5C7791F59B33.png")
@app.route("/slot_symbols.webp")
@app.route("/rare_chigyu.webp")
@app.route("/chigyu.webp")
@app.route("/IMG_1808.jpeg")
@app.route("/IMG_1809.jpeg")
@app.route("/IMG_1810.jpeg")
@app.route("/IMG_1811.jpeg")
@app.route("/IMG_1812.jpeg")
@app.route("/cheese_god.png")
@app.route("/IMG_1813.jpeg")
@app.route("/IMG_1814.png")
@app.route("/IMG_1815.webp")
@app.route("/image.jpeg")
@app.route("/symbol_7_red_topping.png")
@app.route("/symbol_8_eggs.png")
@app.route("/symbol_2_cheese.png")
@app.route("/symbol_1_cow.png")
@app.route("/symbol_4_glasses_woman.png")
@app.route("/symbol_5_glasses_man.png")
@app.route("/symbol_3_cheese_bowl.png")
@app.route("/IMG_2270.jpeg")
@app.route("/IMG_2272.jpeg")
@app.route("/IMG_2273.jpeg")
@app.route("/IMG_2274.jpeg")
@app.route("/IMG_2275.jpeg")
@app.route("/IMG_2278.jpeg")
@app.route("/6DC122D4-AE48-42E8-87FB-F4EDCFF936F4.png")
@app.route("/6D02533F-BA10-4FE1-BBA5-26CC4D0ACE51.png")
@app.route("/A2C59185-A679-40CA-BADA-8047D19D038B.jpeg")
@app.route("/C40BAA47-9665-4588-A85C-9BB7B5D929E9.png")
def web_videoslot_asset():
    from flask import request
    return send_from_directory(str(WEB_DIR), request.path.lstrip("/"))


@app.route("/game-icon/<path:filename>")
def web_game_icon_asset(filename):
    # Lobby artwork stored directly in web/ rather than assets/game-icons/.
    root_assets = {
        "mine.png": "E3F384D6-BAAA-409C-8BEC-2B9B79F2E90A.png",
        "highlow.png": "8B872E80-9F92-407F-9863-DE3EF3205BF4.png",
        "poker.png": "5B00538E-AA3A-4952-A12D-352220DFC090.png",
        "cheegyu_slot.png": "032DD452-ABE7-4126-95D4-58E34C7E8EEA.png",
        "roulette.png": "C91F0459-AE1C-4C40-A0B7-13385CA81B87.png",
        "plinko.png": "56F4B7A0-D49E-4AAB-97AC-0D1251BBF4B3.png",
        "blackjack.png": "7BF25C7C-418D-4F54-AEFC-9B3F4BA58890.png",
        "treasure_hunter.png": "D763A5A6-4E04-484E-94BE-353F4B92CEC6.png",
        "excavation_slot.png": "C5D84440-49D3-4861-A743-9166606FF679.png",
        "coin_flip.png": "CE9C9A5B-1703-4F07-A1C9-38B8568534BB.png",
        "chicken_road.png": "4F0100EA-1040-4D0F-836D-BF9BA47AECB9.png",
        "chicken_classic_road.png": "CCBD4B37-1B30-4507-B8BB-A179B801A8C4.png",
        "crash.png": "36B129DE-89C4-40B7-A23E-49A913450940.png",
    }
    if filename in root_assets:
        return send_from_directory(str(WEB_DIR), root_assets[filename])
    return send_from_directory(str(WEB_DIR / "assets" / "game-icons"), filename)


@app.route("/game_icons.js")
def web_game_icons_script():
    return send_from_directory(str(WEB_DIR), "game_icons.js", mimetype="application/javascript")


def excavation_read_score(cursor, user_id, currency, lock=False):
    if currency == "OWO":
        cursor.execute(
            "INSERT INTO web_owo_balances(user_id,balance) VALUES(?,0) ON CONFLICT(user_id) DO NOTHING",
            (user_id,))
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?",
                       (user_id,))
        row = cursor.fetchone()
        return int(row[0] or 0)
    cursor.execute(
        "INSERT INTO bot_json_data(data_key,payload) VALUES(?,'{}') ON CONFLICT(data_key) DO NOTHING",
        (SCORE_DATA_KEY,))
    cursor.execute(
        "SELECT COALESCE(json_extract(payload, '$.' || json_quote(?)), 0) FROM bot_json_data WHERE data_key=?",
        (user_id, SCORE_DATA_KEY))
    return int(cursor.fetchone()[0] or 0)

def excavation_write_score(cursor, user_id, currency, score):
    if currency == "OWO":
        cursor.execute("UPDATE web_owo_balances SET balance=? WHERE user_id=?",
                       (int(score), user_id))
    else:
        cursor.execute("""
            UPDATE bot_json_data
            SET payload=json_set(COALESCE(payload,'{}'),
                '$."' || ? || '"',?)            WHERE data_key=?
        """, (user_id, int(score), SCORE_DATA_KEY))



# ==================================================
# DAILY REWARDS — 16–26 December 2026
# These routes live in main.py because Railway starts web_only.py,
# which imports the Flask app from this module.
# ==================================================
REWARD_START = datetime(2026, 12, 16, tzinfo=timezone(timedelta(hours=9))).date()
REWARD_END = datetime(2026, 12, 26, tzinfo=timezone(timedelta(hours=9))).date()
REWARD_DAYS = {
    16: {"score": 10000, "label": "10,000 OWO"},
    17: {"score": 20000, "label": "20,000 OWO"},
    18: {"chest": "wooden", "label": "木の宝箱"},
    19: {"score": 30000, "label": "30,000 OWO"},
    20: {"chest": "silver", "label": "銀の宝箱"},
    21: {"score": 50000, "label": "50,000 OWO"},
    22: {"chest": "gold", "label": "金の宝箱"},
    23: {"score": 100000, "label": "100,000 OWO"},
    24: {"chest": "diamond", "label": "ダイヤ宝箱"},
    25: {"chest": "royal", "label": "ロイヤル宝箱"},
    26: {"score": 5000000, "chest": "legendary", "label": "5,000,000 OWO + 伝説の宝箱"},
}
CHEST_PAYOUTS = {
    "wooden": (5000, 25000),
    "silver": (20000, 75000),
    "gold": (50000, 200000),
    "diamond": (100000, 500000),
    "royal": (250000, 1000000),
    "legendary": (1000000, 5000000),
}

def rewards_ensure_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_daily_reward_claims (
            user_id TEXT NOT NULL,
            reward_date DATE NOT NULL,
            score_amount BIGINT NOT NULL DEFAULT 0,
            chest_type TEXT,
            claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, reward_date)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_reward_chests (
            chest_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            chest_type TEXT NOT NULL,
            claimed_date DATE NOT NULL,
            opened_at TEXT,
            payout BIGINT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_web_reward_chests_user_unopened
        ON web_reward_chests(user_id, chest_type) WHERE opened_at IS NULL
    """)

def rewards_today():
    return datetime.now(timezone(timedelta(hours=9))).date()

def rewards_user_id():
    user = session.get("user")
    return str(user.get("id")) if isinstance(user, dict) and user.get("id") else None

@app.get("/api/rewards/state")
def api_rewards_state():
    user_id = rewards_user_id()
    if not user_id:
        return jsonify({"error": "login_required", "message": "Discordでログインしてください。"}), 401
    today = rewards_today()
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                score = excavation_read_score(cursor, user_id, "OWO")
                cursor.execute("SELECT reward_date FROM web_daily_reward_claims WHERE user_id=?", (user_id,))
                claimed = {to_isoformat(row[0]) for row in cursor.fetchall()}
                cursor.execute("""
                    SELECT chest_type, COUNT(*) FROM web_reward_chests
                    WHERE user_id=? AND opened_at IS NULL GROUP BY chest_type
                """, (user_id,))
                chest_counts = {row[0]: int(row[1]) for row in cursor.fetchall()}
            connection.commit()
        days = []
        for day, reward in REWARD_DAYS.items():
            reward_date = datetime(2026, 12, day).date()
            days.append({
                "day": day, "date": reward_date.isoformat(),
                "label": reward["label"], "chest": bool(reward.get("chest")),
                "claimed": reward_date.isoformat() in claimed
            })
        chests = [{"type": kind, "count": count} for kind, count in chest_counts.items() if count]
        return jsonify({
            "today": today.isoformat(), "balance": score, "days": days, "chests": chests,
            "today_available": REWARD_START <= today <= REWARD_END,
            "today_claimed": today.isoformat() in claimed
        })
    except Exception:
        app.logger.exception("Daily rewards state failed")
        return jsonify({"error": "rewards_unavailable", "message": "ログインボーナスを取得できませんでした。"}), 503

@app.post("/api/rewards/claim")
def api_rewards_claim():
    user_id = rewards_user_id()
    if not user_id:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordでログインしてください。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    today = rewards_today()
    if not REWARD_START <= today <= REWARD_END:
        return jsonify({"ok": False, "error": "outside_event", "message": "ログインボーナスの開催期間外です。"}), 400
    reward = REWARD_DAYS[today.day]
    score = int(reward.get("score", 0))
    chest = reward.get("chest")
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                cursor.execute("SELECT ?", (user_id + ":daily-reward",))
                cursor.execute(
                    "SELECT 1 FROM web_daily_reward_claims WHERE user_id=? AND reward_date=?",
                    (user_id, today)
                )
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"ok": False, "error": "already_claimed", "message": "今日は受取済みです。"}), 409
                score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                if score:
                    score += score
                    excavation_write_score(cursor, user_id, "OWO", score)
                if chest:
                    cursor.execute(
                        "INSERT INTO web_reward_chests(user_id,chest_type,claimed_date) VALUES(?,?,?)",
                        (user_id, chest, today)
                    )
                cursor.execute("""
                    INSERT INTO web_daily_reward_claims(user_id,reward_date,score_amount,chest_type)
                    VALUES(?,?,?,?)
                """, (user_id, today, score, chest))
            connection.commit()
        message = f"{score:,} OWOを受け取りました。" if score else "宝箱を獲得しました。"
        if chest:
            message += f" {chest} chestも追加！"
        return jsonify({"ok": True, "score": score, "chest": chest, "balance": score, "message": message})
    except Exception:
        app.logger.exception("Daily rewards claim failed")
        return jsonify({"ok": False, "error": "claim_failed", "message": "受取処理に失敗しました。"}), 503

@app.post("/api/rewards/open-chest")
def api_rewards_open_chest():
    user_id = rewards_user_id()
    if not user_id:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordでログインしてください。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    data = request.get_json(silent=True) or {}
    chest_type = str(data.get("type") or "")
    if chest_type not in CHEST_PAYOUTS:
        return jsonify({"ok": False, "error": "invalid_chest", "message": "宝箱の種類が不正です。"}), 400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                cursor.execute("SELECT ?", (user_id + ":daily-reward",))
                cursor.execute("""
                    SELECT chest_id FROM web_reward_chests
                    WHERE user_id=? AND chest_type=? AND opened_at IS NULL
                    ORDER BY chest_id LIMIT 1
                """, (user_id, chest_type))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_chest", "message": "その宝箱を持っていません。"}), 404
                low, high = CHEST_PAYOUTS[chest_type]
                payout = low + secrets.randbelow(high - low + 1)
                score = excavation_read_score(cursor, user_id, "OWO", lock=True) + payout
                excavation_write_score(cursor, user_id, "OWO", score)
                cursor.execute(
                    "UPDATE web_reward_chests SET opened_at=CURRENT_TIMESTAMP,payout=? WHERE chest_id=?",
                    (payout, int(row[0]))
                )
            connection.commit()
        return jsonify({"ok": True, "payout": payout, "balance": score})
    except Exception:
        app.logger.exception("Daily reward chest opening failed")
        return jsonify({"ok": False, "error": "open_failed", "message": "宝箱を開けられませんでした。"}), 503


@app.post("/api/royal-jewel-blast/spin")
def api_royal_jewel_blast_spin():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied_token or not secrets.compare_digest(token, supplied_token):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    bet = data.get("bet", 250)
    if isinstance(bet, bool) or not isinstance(bet, int) or bet < 50 or bet > 100000 or bet % 50 != 0:
        return jsonify({"ok": False, "error": "invalid_bet"}), 400
    user_id = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT ?", (user_id,))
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
                    app.logger.error("Royal Jewel Blast debit mismatch user=%s", user_id)
                    return jsonify({"ok": False, "error": "debit_failed"}), 503
            connection.commit()
        return jsonify({"ok": True, "bet": bet, "currency": "OWO",
                        "balance": verified_score})
    except Exception:
        app.logger.exception("Royal Jewel Blast spin debit failed")
        return jsonify({"ok": False, "error": "spin_debit_failed"}), 503


@app.post("/api/royal-jewel-blast/settle")
def api_royal_jewel_blast_settle():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied_token or not secrets.compare_digest(token, supplied_token):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    try:
        data = request.get_json(silent=True) or {}
        payout = int(data.get("payout", 0))
        if payout < 0 or payout > 100000000:
            return jsonify({"ok": False, "error": "invalid_payout"}), 400
        user_id = str(user["id"])
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT ?", (user_id,))
                score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                new_score = score + payout
                if payout:
                    excavation_write_score(cursor, user_id, "OWO", new_score)
                    verified = excavation_read_score(cursor, user_id, "OWO", lock=True)
                    if verified != new_score:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "settlement_failed"}), 503
            connection.commit()
        return jsonify({"ok": True, "payout": payout, "balance": new_score, "currency": "OWO"})
    except Exception:
        app.logger.exception("Royal Jewel Blast payout settlement failed")
        return jsonify({"ok": False, "error": "settlement_failed"}), 503

@app.post("/api/royal-jewel-blast/log-win")
def api_royal_jewel_blast_log_win():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied_token or not secrets.compare_digest(token, supplied_token):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    try:
        data = request.get_json(silent=True) or {}
        bet = data.get("bet", 0)
        payout = data.get("payout", 0)
        if (isinstance(bet, bool) or not isinstance(bet, int) or
                isinstance(payout, bool) or not isinstance(payout, int) or
                bet <= 0 or payout <= bet or payout > 100000000):
            return jsonify({"ok": True, "logged": False})
        # 純増1 OWO以上の勝利を、共通WIN FEEDとDiscord勝利ログの両方へ送る。
        # schedule_web_coin_log内でOWOの純増を判定し、通常勝利はCasino Win Log、
        # 大当たりはCasino Win LogとBig Win Logへ送信する。
        net_profit = payout - bet
        schedule_web_coin_log(
            user,
            "ROYAL JEWEL BLAST",
            "WIN",
            net_profit,
            0,
            net_profit,
            details=f"BET: {bet:,} OWO | PAYOUT: {payout:,} OWO",
        )
        return jsonify({"ok": True, "logged": True, "queued": True, "net_profit": net_profit})
    except Exception:
        app.logger.exception("Royal Jewel Blast win feed logging failed")
        return jsonify({"ok": False, "error": "win_log_failed"}), 503


def record_web_game_activity(cursor, user, game, currency, bet, win_amount, net_result):
    # WIN FEEDはOWOかつ純増1以上の結果だけを保存する。
    if str(currency or "").upper() != "OWO" or int(net_result or 0) <= 0:
        return
    cursor.execute("CREATE TABLE IF NOT EXISTS web_game_activity (activity_id INTEGER PRIMARY KEY AUTOINCREMENT,user_id TEXT NOT NULL,display_name TEXT NOT NULL,game_name TEXT NOT NULL,currency TEXT NOT NULL,bet BIGINT NOT NULL DEFAULT 0,win_amount BIGINT NOT NULL DEFAULT 0,net_result BIGINT NOT NULL DEFAULT 0,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("INSERT INTO web_game_activity (user_id,display_name,game_name,currency,bet,win_amount,net_result) VALUES (?,?,?,?,?,?,?)", (str(user.get('id') or ''),str(user.get('display_name') or user.get('username') or 'Player')[:80],game,currency,max(0,int(bet)),max(0,int(win_amount)),int(net_result)))


# ==================================================
# CRASH GAME — routes registered on Railway's live Flask app (main.py)
# ==================================================
def crash_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_crash_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            bet BIGINT NOT NULL,
            crash_multiplier NUMERIC(10,2) NOT NULL,
            crash_after_seconds NUMERIC(12,5) NOT NULL,
            started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
            finished BOOLEAN NOT NULL DEFAULT FALSE,
            cashed_out BOOLEAN NOT NULL DEFAULT FALSE,
            payout BIGINT NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS web_crash_active_idx ON web_crash_rounds(user_id) WHERE finished=FALSE")

def crash_currency(data):
    currency = data.get("currency", "OWO")
    return currency if currency in ("MTC", "OWO") else None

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
        with connect() as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT ?", (str(user["id"]),))
                score = excavation_read_score(cursor, str(user["id"]), currency)
                cursor.execute("""
                    SELECT round_id, bet, currency, crash_after_seconds,
                           (julianday('now') - julianday(started_at)) * 86400.0, cashed_out, payout
                    FROM web_crash_rounds
                    WHERE user_id=? AND finished=FALSE
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]),))
                row = cursor.fetchone()
                active = None
                if row:
                    rid, bet, round_currency, crash_after, elapsed, cashed, payout = row
                    elapsed = float(elapsed or 0)
                    crash_after = float(crash_after)
                    if elapsed >= crash_after:
                        cursor.execute("UPDATE web_crash_rounds SET finished=TRUE WHERE round_id=?", (rid,))
                        if not cashed:
                            record_web_game_activity(cursor, user, "CRASH", round_currency, bet, 0, -bet)
                    else:
                        active = {
                            "round_id": int(rid), "bet": int(bet), "currency": round_currency,
                            "elapsed": elapsed, "multiplier": round(float(crash_multiplier_at(elapsed)), 2),
                            "cashed_out": bool(cashed), "payout": int(payout or 0)
                        }
            connection.commit()
        return jsonify({"ok": True, "balance": score, "currency": currency, "active": active})
    except Exception:
        app.logger.exception("Crash state failed")
        return jsonify({"error": "state_unavailable"}), 503

@app.post("/api/crash/start")
def api_crash_start():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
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
        with connect() as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT ?", (str(user["id"]),))
                cursor.execute("SELECT round_id FROM web_crash_rounds WHERE user_id=? AND finished=FALSE LIMIT 1", (str(user["id"]),))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のラウンドがあるよ。"}), 409
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "balance": score,
                                    "message": "選択中のスコア残高が足りないよ。"}), 400
                excavation_write_score(cursor, str(user["id"]), currency, score - bet)
                crash_mult = 1.00 if secrets.randbelow(1000) < 30 else min(
                    120.0, max(1.01, .97 / max(.0001, 1 - secrets.randbelow(999900) / 1000000)))
                crash_mult = math.floor(crash_mult * 100) / 100
                crash_after = crash_seconds_for_multiplier(crash_mult)
                cursor.execute("""
                    INSERT INTO web_crash_rounds
                    (user_id,currency,bet,crash_multiplier,crash_after_seconds)
                    VALUES(?,?,?,?,?) RETURNING round_id
                """, (str(user["id"]), currency, bet, crash_mult, crash_after))
                round_id = int(cursor.fetchone()[0])
            connection.commit()
        return jsonify({"ok": True, "round_id": round_id, "balance": score - bet,
                        "bet": bet, "currency": currency})
    except Exception:
        app.logger.exception("Crash start failed")
        return jsonify({"error": "start_failed"}), 503

@app.post("/api/crash/cashout")
def api_crash_cashout():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT ?", (str(user["id"]),))
                cursor.execute("""
                    SELECT round_id, bet, currency, crash_after_seconds,
                           (julianday('now') - julianday(started_at)) * 86400.0
                    FROM web_crash_rounds
                    WHERE user_id=? AND finished=FALSE
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]),))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error": "no_round", "message": "利確できるラウンドがないよ。"}), 409
                rid, bet, currency, crash_after, elapsed = row
                if float(elapsed or 0) >= float(crash_after):
                    cursor.execute("UPDATE web_crash_rounds SET finished=TRUE WHERE round_id=?", (rid,))
                    record_web_game_activity(cursor, user, "CRASH", currency, bet, 0, -bet)
                    connection.commit()
                    score = excavation_read_score(cursor, str(user["id"]), currency)
                    return jsonify({"error": "crashed", "balance": score}), 409
                multiplier = round(crash_multiplier_at(float(elapsed or 0)), 2)
                payout = int(int(bet) * multiplier)
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                cursor.execute("""
                    UPDATE web_crash_rounds SET finished=TRUE, cashed_out=TRUE, payout=?
                    WHERE round_id=?
                """, (payout, rid))
                record_web_game_activity(cursor, user, "CRASH", currency, bet, payout, payout - int(bet))
            connection.commit()
        return jsonify({"ok": True, "balance": score + payout, "payout": payout,
                        "multiplier": multiplier, "currency": currency})
    except Exception:
        app.logger.exception("Crash cashout failed")
        return jsonify({"error": "cashout_failed"}), 503

@app.get("/chicken")
@app.get("/chicken.html")
def chicken_page():
    # Keep the original MR Chicken Road game UI and gameplay.
    response = send_from_directory(str(WEB_DIR / "chicken-classic-road"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/mine")
@app.get("/mine.html")
def mine_page():
    return send_from_directory(str(WEB_DIR), "mine.html")


def mine_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_mine_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            board_size INTEGER NOT NULL,
            bomb_count INTEGER NOT NULL,
            bet BIGINT NOT NULL,
            bomb_positions TEXT NOT NULL,
            revealed_positions TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            payout BIGINT NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS web_mine_one_active_round
        ON web_mine_rounds(user_id, currency) WHERE status='active'
    """)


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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                score = excavation_read_score(cursor, str(user["id"]), currency)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                    FROM web_mine_rounds WHERE user_id=? AND currency=? AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]), currency))
                game = mine_round_payload(cursor.fetchone())
            connection.commit()
        return jsonify({"balance": score, "currency": currency, "game": game})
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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                score = excavation_read_score(cursor, user_id, currency, lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りません。"}), 400
                excavation_write_score(cursor, user_id, currency, score - bet)
                cursor.execute("""
                    INSERT INTO web_mine_rounds(user_id,currency,board_size,bomb_count,bet,bomb_positions)
                    VALUES(?,?,?,?,?,?)
                    RETURNING round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                """, (user_id, currency, size, bombs, bet, json.dumps(bomb_positions)))
                game = mine_round_payload(cursor.fetchone())
                score -= bet
            connection.commit()
        return jsonify({"ok": True, "balance": score, "game": game})
    except sqlite3.IntegrityError:
        app.logger.info("Mine start blocked by active round")
        return jsonify({"error": "active_round", "message": "進行中のMINEゲームがあります。続きからプレイしてね。"}), 409
    except Exception:
        app.logger.exception("Mine start failed")
        return jsonify({"error": "start_failed", "message": "開始に失敗しました。残高を確認してね。"}), 503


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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                    FROM web_mine_rounds WHERE round_id=? AND user_id=?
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
                cursor.execute("SELECT currency FROM web_mine_rounds WHERE round_id=?", (round_id,))
                currency = cursor.fetchone()[0]
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                if index in bombs:
                    cursor.execute("UPDATE web_mine_rounds SET status='lost',finished_at=CURRENT_TIMESTAMP WHERE round_id=?", (round_id,))
                    record_web_game_activity(cursor, user, "MINE", currency, game["bet"], 0, -game["bet"])
                    game["status"] = "lost"
                    game["bombs"] = bombs
                    bomb = True
                else:
                    revealed.append(index)
                    status = "won" if len(revealed) == game["size"] ** 2 - game["bomb_count"] else "active"
                    cursor.execute("""
                        UPDATE web_mine_rounds SET revealed_positions=?,status=?,
                            finished_at=CASE WHEN ?='won' THEN CURRENT_TIMESTAMP ELSE NULL END
                        WHERE round_id=?
                    """, (json.dumps(revealed), status, status, round_id))
                    game["revealed"] = revealed
                    game["status"] = status
                    bomb = False
                    if status == "won":
                        probability = 1.0
                        total = game["size"] ** 2
                        for step in range(len(revealed)):
                            probability *= (total-game["bomb_count"]-step)/(total-step)
                        payout = int(game["bet"] * 0.97 / probability)
                        excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                        score += payout
                        cursor.execute("UPDATE web_mine_rounds SET payout=? WHERE round_id=?", (payout, round_id))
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
        if game.get("status") == "won":
            mine_net = int(game.get("payout", 0)) - int(game.get("bet", 0))
            schedule_web_coin_log(
                {"id": user.get("id"), "display_name": user.get("display_name") or user.get("username") or "Player", "currency": currency},
                "MINE", "WIN", mine_net, int(score) - int(game.get("payout", 0)), int(score),
                f"BET: {int(game.get('bet', 0)):,} / 盤面: {game.get('size')}×{game.get('size')} / 爆弾: {game.get('bomb_count')} / 安全マス全開放",
                int(game.get("payout", 0)),
            )
        return jsonify({"ok": True, "balance": score, "game": game, "bomb": bomb})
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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds WHERE round_id=? AND user_id=?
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
                cursor.execute("UPDATE web_mine_rounds SET status='cashed_out',payout=?,finished_at=CURRENT_TIMESTAMP WHERE round_id=?",
                               (payout, round_id))
                record_web_game_activity(cursor, user, "MINE", currency, game["bet"], payout, payout-game["bet"])
                game["status"] = "cashed_out"
                game["payout"] = payout
                game["bombs"] = [int(x) for x in (json.loads(row[4]) if isinstance(row[4], str) else row[4])]
            connection.commit()
        mine_net = int(payout) - int(game.get("bet", 0))
        schedule_web_coin_log(
            {"id": user.get("id"), "display_name": user.get("display_name") or user.get("username") or "Player", "currency": currency},
            "MINE", "WIN", mine_net, int(score), int(score) + int(payout),
            f"BET: {int(game.get('bet', 0)):,} / 盤面: {game.get('size')}×{game.get('size')} / 爆弾: {game.get('bomb_count')} / 安全マス: {len(game.get('revealed', []))} / CASH OUT",
            int(payout),
        )
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "game": game})
    except Exception:
        app.logger.exception("Mine cashout failed")
        return jsonify({"error": "cashout_failed", "message": "CASH OUTに失敗しました。"}), 503


@app.route("/plinko")
def web_plinko_page():
    if not session.get("user"):
        return redirect("/login")
    return send_from_directory(str(WEB_DIR), "plinko.html")


def _simulate_plinko_2d(rows=16):
    """Simulate a continuous Plinko path and never finish above the pockets."""
    import math
    import random

    rows = max(8, min(24, int(rows)))
    rng = random.SystemRandom()
    center, top, slot_y = 540.0, 41.0, 726.0
    spacing = min(44.0, 760.0 / (rows + 1))
    row_gap = (slot_y - top) / (rows - 1)
    x, y = center, 12.0
    vx, vy = rng.uniform(-100.0, 100.0), 0.0
    radius, peg_radius = 14.0, min(5.5, spacing * 0.125)
    gravity, restitution = 1550.0, 0.28
    dt = 1.0 / 480.0
    pegs = []
    for row in range(rows):
        visible = row + 2
        py = top + row * row_gap
        for j in range(visible + 1):
            pegs.append((center - visible * spacing / 2 + j * spacing, py))

    frames = [[round(x, 2), round(y, 2)]]
    left_bound = center - (rows + 1) * spacing / 2 - 24.0
    right_bound = center + (rows + 1) * spacing / 2 + 24.0
    pocket = None
    pocket_left = pocket_right = None

    # Continue the actual physics until the ball clears the final peg row.
    # There is no elapsed-time or frame-count cutoff.
    tick = 0
    while y < slot_y + radius + peg_radius:
        vy += gravity * dt
        x += vx * dt
        y += vy * dt

        if x < left_bound + radius:
            x, vx = left_bound + radius, abs(vx) * restitution
        elif x > right_bound - radius:
            x, vx = right_bound - radius, -abs(vx) * restitution

        for px, py in pegs:
            dx, dy = x - px, y - py
            min_dist = radius + peg_radius
            d2 = dx * dx + dy * dy
            if d2 < min_dist * min_dist:
                dist = math.sqrt(d2)
                if dist < 1e-6:
                    speed = math.hypot(vx, vy)
                    nx, ny = (-vx / speed, -vy / speed) if speed > 1e-6 else (0.0, -1.0)
                else:
                    nx, ny = dx / dist, dy / dist
                overlap = min_dist - dist
                x += nx * overlap
                y += ny * overlap
                vn = vx * nx + vy * ny
                if vn < 0:
                    impulse = (1.0 + restitution) * vn
                    vx -= impulse * nx
                    vy -= impulse * ny
                    vx *= 0.985

        if tick % 2 == 0:
            frames.append([round(x, 2), round(y, 2)])
        # Keep peg collisions active through the lowest peg row.
        tick += 1

    left_edge = center - (rows + 1) * spacing / 2
    pocket = max(0, min(rows, int(math.floor((x - left_edge) / spacing))))
    pocket_left = left_edge + pocket * spacing + radius * 0.35
    pocket_right = pocket_left + spacing - radius * 0.7

    # Continue the same trajectory down inside the selected pocket until the
    # whole ball clears the 43px pocket body. Side walls prevent crossing bins.
    pocket_tick = 0
    while y < slot_y + 43 + radius + 2:
        vy += gravity * dt
        x += vx * dt
        y += vy * dt
        if x < pocket_left:
            x, vx = pocket_left, abs(vx) * 0.22
        elif x > pocket_right:
            x, vx = pocket_right, -abs(vx) * 0.22
        if pocket_tick % 2 == 0:
            frames.append([round(x, 2), round(y, 2)])
        pocket_tick += 1

    if not frames or frames[-1] != [round(x, 2), round(y, 2)]:
        frames.append([round(x, 2), round(y, 2)])
    return frames, pocket


def _plinko_multipliers(rows=16, risk="medium"):
    """Return symmetric multipliers calibrated to about 95% RTP where the base RTP exceeds 100%."""
    curves = {
        "low":    [3.0, 2.2, 1.8, 1.5, 1.3, 1.15, 1.05, 0.95, 0.85, 0.95, 1.05, 1.15, 1.3, 1.5, 1.8, 2.2, 3.0],
        "medium": [16, 9, 4, 2, 1.5, 1.2, 1, 0.75, 0.5, 0.75, 1, 1.2, 1.5, 2, 4, 9, 16],
        "high":   [100, 40, 15, 6, 3, 1.5, 0.8, 0.4, 0.2, 0.4, 0.8, 1.5, 3, 6, 15, 40, 100],
    }
    # Per-row/risk scaling factors; only configurations whose original RTP exceeded 100% are adjusted.
    rtp_scales = {
        "low": {8: 0.854233, 9: 0.860672, 10: 0.885813, 11: 0.889409, 12: 0.908013, 13: 0.912262, 14: 0.924642, 15: 0.925679, 16: 0.936805},
        "medium": {9: 0.785657, 10: 0.861342, 11: 0.887073, 12: 0.945434},
        "high": {9: 0.408410, 10: 0.502168, 11: 0.584970, 12: 0.676766, 13: 0.752328, 14: 0.834635, 15: 0.908002},
    }
    risk = str(risk).lower()
    risk = {"med": "medium", "mid": "medium", "normal": "medium"}.get(risk, risk)
    rows = max(8, min(24, int(rows)))
    if rows == 8 and risk == "medium":
        values = [3.8, 2.4, 1.4, 0.75, 0.45, 0.75, 1.4, 2.4, 3.8]
    elif rows == 8 and risk == "high":
        values = [5.2, 2.6, 1.1, 0.5, 0.25, 0.5, 1.1, 2.6, 5.2]
    else:
        base = curves.get(risk, curves["medium"])
        count = rows + 1
        values = []
        for index in range(count):
            position = index * 16 / (count - 1)
            low = int(position)
            high = min(16, low + 1)
            fraction = position - low
            values.append(base[low] * (1 - fraction) + base[high] * fraction)
    scale = rtp_scales.get(risk, {}).get(rows, 1.0)
    return [round(value * scale, 2) for value in values]


@app.route("/api/owo/events", methods=["GET"])
def web_owo_score_events():
    """Push OWO balance changes to browsers by polling Turso."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"authenticated": False}), 401
    if not TURSO_DATABASE_URL or not TURSO_AUTH_TOKEN:
        return jsonify({"error": "database_unavailable"}), 503
    user_id = str(user["id"])
    def stream():
        previous_balance = None
        last_heartbeat = time.monotonic()
        while True:
            try:
                with pooled_connection() as connection:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT balance FROM web_owo_balances WHERE user_id=?",
                            (user_id,),
                        )
                        row = cursor.fetchone()
                balance = int(row[0] or 0) if row else 0
                if balance != previous_balance:
                    yield "event: balance\ndata: " + json.dumps({"balance": balance}) + "\n\n"
                    previous_balance = balance
                    last_heartbeat = time.monotonic()
                elif time.monotonic() - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
                time.sleep(1)
            except GeneratorExit:
                raise
            except Exception:
                app.logger.exception("OWO balance event stream failed")
                return
    response = Response(stream(), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    return response


@app.route("/api/plinko/balance", methods=["GET"])
def web_plinko_score():
    """Fast, dedicated live OWO balance read for the Plinko HUD."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"authenticated": False}), 401
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id=?",
                    (str(user["id"]),),
                )
                row = cursor.fetchone()
                score = int(row[0] or 0) if row else 0
        response = jsonify({"authenticated": True, "owo_balance": score})
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response
    except Exception:
        app.logger.exception("Plinko live balance read failed")
        return jsonify({"error": "balance_unavailable"}), 503


@app.route("/api/plinko/play", methods=["POST"])
def web_plinko_play():
    """Reserve a Plinko bet immediately; payout is credited only at pocket arrival."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable", "message": "OWOデータベースに接続できません。"}), 503

    payload = request.get_json(silent=True) or {}
    try:
        raw_bet = payload.get("bet", payload.get("stake", payload.get("amount", 100)))
        if isinstance(raw_bet, str):
            raw_bet = raw_bet.replace(",", "").replace("OWO", "").strip()
        bet = int(float(raw_bet))
        rows = int(float(payload.get("rows", 12)))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_input", "message": "BETとROWSは数値で指定してください。"}), 400

    risk = str(payload.get("risk", "med") or "med").strip().lower()
    risk = {"med": "medium", "mid": "medium", "normal": "medium"}.get(risk, risk)
    if risk not in ("low", "medium", "high"):
        risk = "medium"
    if bet < 1 or bet > 1000000:
        return jsonify({"error": "invalid_bet", "message": "BETは1〜1,000,000 OWOにしてください。"}), 400
    if rows < 8 or rows > 16:
        return jsonify({"error": "invalid_rows", "message": "ROWSは8〜16にしてください。"}), 400

    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or len(raw_steps) != rows:
        return jsonify({"error": "invalid_steps", "message": "球の経路が不正です。"}), 400
    if any(type(step) is not int or step not in (0, 1) for step in raw_steps):
        return jsonify({"error": "invalid_steps", "message": "球の経路が不正です。"}), 400

    steps = raw_steps
    pocket = sum(steps)
    multiplier = _plinko_multipliers(rows, risk)[pocket]
    gross_payout = int(math.floor(bet * multiplier + 0.5))
    user_id = str(user["id"])
    settlement_id = secrets.token_urlsafe(24)

    try:
        payout, vip_cashback, is_vip = web_vip_adjust_settlement(user_id, bet, gross_payout)
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_plinko_pending (
                        settlement_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        stake BIGINT NOT NULL,
                        payout BIGINT NOT NULL,
                        vip_cashback BIGINT NOT NULL DEFAULT 0,
                        multiplier DOUBLE PRECISION NOT NULL,
                        pocket INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        settled_at TEXT
                    )
                """)
                cursor.execute(
                    "INSERT INTO web_owo_balances(user_id,balance) VALUES(?,0) ON CONFLICT(user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id=?",
                    (user_id,),
                )
                before = int((cursor.fetchone() or [0])[0] or 0)
                if before < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "OWO残高が足りません。", "balance": before}), 400
                after = before - bet
                cursor.execute(
                    "UPDATE web_owo_balances SET balance=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                    (after, user_id),
                )
                cursor.execute("""
                    INSERT INTO web_plinko_pending
                    (settlement_id,user_id,stake,payout,vip_cashback,multiplier,pocket,status)
                    VALUES(?,?,?,?,?,?,?,'pending')
                """, (settlement_id, user_id, bet, payout, vip_cashback, multiplier, pocket))
            connection.commit()
        return jsonify({
            "ok": True, "settlement_id": settlement_id, "bet": bet,
            "rows": rows, "risk": risk, "steps": steps, "pocket": pocket,
            "multiplier": multiplier, "payout": payout,
            "vip_cashback": vip_cashback, "is_vip": is_vip,
            "balance": after, "status": "pending",
        })
    except Exception:
        app.logger.exception("OWO PLINKO bet reservation failed")
        return jsonify({"error": "play_failed", "message": "ベットの確定に失敗しました。残高を確認してください。"}), 503


@app.route("/api/plinko/settle", methods=["POST"])
def web_plinko_settle():
    """Credit the payout once, after the client has completed the landing animation."""
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    payload = request.get_json(silent=True) or {}
    settlement_id = str(payload.get("settlement_id") or "")
    if not settlement_id or len(settlement_id) > 128:
        return jsonify({"error": "invalid_settlement", "message": "精算情報が不正だよ。"}), 400

    user_id = str(user["id"])
    try:
        with pooled_connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        SELECT stake,payout,vip_cashback,multiplier,pocket,status
                        FROM web_plinko_pending
                        WHERE settlement_id=? AND user_id=?
                    """, (settlement_id, user_id))
                    row = cursor.fetchone()
                    if not row:
                        connection.rollback()
                        return jsonify({"error": "settlement_not_found", "message": "精算情報が見つからないよ。"}), 404
                    stake, payout, vip_cashback = int(row[0]), int(row[1]), int(row[2])
                    multiplier, pocket, status = float(row[3]), int(row[4]), str(row[5])
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (user_id,))
                    score_row = cursor.fetchone()
                    before = int(score_row[0] or 0) if score_row else 0
                    if status == "settled":
                        connection.commit()
                        return jsonify({"ok": True, "already_settled": True, "balance": before,
                                        "stake": stake, "payout": payout, "vip_cashback": vip_cashback,
                                        "multiplier": multiplier, "pocket": pocket})
                    after = before + payout + vip_cashback
                    cursor.execute("UPDATE web_owo_balances SET balance=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                                   (after, user_id))
                    cursor.execute("""
                        UPDATE web_plinko_pending SET status='settled',settled_at=CURRENT_TIMESTAMP
                        WHERE settlement_id=? AND user_id=?
                    """, (settlement_id, user_id))
                connection.commit()
        net_change = payout + vip_cashback - stake
        record_coin({"type": "web_plinko_play", "user_id": user_id, "stake": stake,
                     "multiplier": multiplier, "payout": payout, "vip_cashback": vip_cashback,
                     "is_vip": bool(vip_cashback), "before": before - stake,
                     "after": after, "net_change": net_change, "pocket": pocket, "source": "web"})
        schedule_web_coin_log(
            user, "プリンコ", "結果", net_change, before - stake, after,
            f"投入: {stake:,} score / 払い戻し: {payout:,} score / 倍率: x{multiplier:g} / 純増減: {net_change:+,} score / ポケット: {pocket}",
            payout=payout,
        )
        return jsonify({"ok": True, "stake": stake, "payout": payout, "vip_cashback": vip_cashback,
                        "multiplier": multiplier, "pocket": pocket, "balance": after,
                        "net_change": net_change})
    except Exception:
        app.logger.exception("Could not settle Plinko play")
        return jsonify({"error": "settlement_failed", "message": "払い戻しの精算に失敗したよ。再読み込みして確認してね。"}), 503

@app.route("/roulette")
def web_roulette_page():
    return send_from_directory(str(WEB_DIR), "roulette.html")


@app.route("/roulette-chip-sound")
def web_roulette_chip_sound():
    audio_b64 = (WEB_DIR / "roulette-chip.mp3.b64").read_text(encoding="ascii")
    return Response(base64.b64decode(audio_b64), mimetype="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=31536000"})


ROULETTE_WHEEL_ORDER = [
    0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8,
    23, 10, 5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12,
    35, 3, 26,
]
ROULETTE_WEB_RED = {
    1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36
}


@app.route("/api/roulette/spin", methods=["POST"])
def web_roulette_spin():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403

    payload = request.get_json(silent=True) or {}
    currency = str(payload.get("currency", "$")).upper()
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    raw_bets = payload.get("bets")
    if not isinstance(raw_bets, list) or not raw_bets or len(raw_bets) > 100:
        return jsonify({"error": "invalid_bets", "message": "チップを置いてからスピンしてね。"}), 400

    valid_types = {"number", "split", "corner", "red", "black", "odd", "even", "low", "high", "dozen1", "dozen2", "dozen3", "column1", "column2", "column3"}
    bets = []
    total_stake = 0
    try:
        for item in raw_bets:
            if not isinstance(item, dict):
                raise ValueError
            bet_type = str(item.get("type", ""))
            raw_value = item.get("value", 0)
            amount = int(item.get("amount", 0))
            if bet_type not in valid_types or amount < 1 or amount > 1000000:
                raise ValueError
            if bet_type == "number":
                value = int(raw_value)
                if not 0 <= value <= 36:
                    raise ValueError
            elif bet_type in ("split", "corner"):
                nums = sorted(int(part) for part in str(raw_value).split(","))
                if len(nums) != (2 if bet_type == "split" else 4) or len(set(nums)) != len(nums):
                    raise ValueError
                if any(n < 0 or n > 36 for n in nums):
                    raise ValueError
                def roulette_position(n):
                    return None if n == 0 else ((n - 1) // 3, 2 - ((n - 1) % 3))
                if bet_type == "split":
                    if 0 in nums:
                        valid = next(n for n in nums if n != 0) in (1, 2, 3)
                    else:
                        c1, r1 = roulette_position(nums[0])
                        c2, r2 = roulette_position(nums[1])
                        valid = (r1 == r2 and abs(c1-c2) == 1) or (c1 == c2 and abs(r1-r2) == 1)
                    if not valid:
                        raise ValueError
                else:
                    if 0 in nums:
                        raise ValueError
                    positions = [roulette_position(n) for n in nums]
                    cols = sorted({p[0] for p in positions})
                    rows = sorted({p[1] for p in positions})
                    valid = len(cols) == 2 and len(rows) == 2 and set(positions) == {(c, r) for c in cols for r in rows}
                    if not valid:
                        raise ValueError
                value = ",".join(str(n) for n in nums)
            else:
                value = 0
            total_stake += amount
            bets.append({"type": bet_type, "value": value, "amount": amount})
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_bets", "message": "賭け内容を確認してね。"}), 400

    if total_stake < 1 or total_stake > 1000000:
        return jsonify({"error": "stake_range", "message": "合計投入額は1〜1,000,000 MTCにしてね。"}), 400

    # 出目は画面上の物理ボールが実際に止まったポケットを受け取る。
    # サーバー側で別の数字を先に抽選してボールを誘導する処理は行わない。
    try:
        landed = int(payload.get("landed_number"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_result", "message": "抽選結果を確認できません。"}), 400
    if landed not in ROULETTE_WHEEL_ORDER:
        return jsonify({"error": "invalid_result", "message": "抽選結果が不正です。"}), 400
    color = "green" if landed == 0 else ("red" if landed in ROULETTE_WEB_RED else "black")
    payout = 0
    winning = []
    for bet in bets:
        kind, value, amount = bet["type"], bet["value"], bet["amount"]
        won = False
        multiplier = 0
        if kind == "number":
            won, multiplier = landed == value, 36
        elif kind == "split":
            won, multiplier = landed in [int(n) for n in value.split(",")], 18
        elif kind == "corner":
            won, multiplier = landed in [int(n) for n in value.split(",")], 9
        elif kind == "red":
            won, multiplier = color == "red", 2
        elif kind == "black":
            won, multiplier = color == "black", 2
        elif kind == "odd":
            won, multiplier = landed != 0 and landed % 2 == 1, 2
        elif kind == "even":
            won, multiplier = landed != 0 and landed % 2 == 0, 2
        elif kind == "low":
            won, multiplier = 1 <= landed <= 18, 2
        elif kind == "high":
            won, multiplier = 19 <= landed <= 36, 2
        elif kind.startswith("dozen"):
            group = int(kind[-1])
            won, multiplier = (group - 1) * 12 < landed <= group * 12, 3
        elif kind.startswith("column"):
            column = int(kind[-1])
            won, multiplier = landed != 0 and (landed - 1) % 3 == column - 1, 3
        returned = amount * multiplier if won else 0
        payout += returned
        if won:
            winning.append({"type": kind, "value": value, "amount": amount, "payout": returned})

    payout, vip_cashback, is_vip = web_vip_adjust_settlement(str(user["id"]), total_stake, payout)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                before = web_hl_score(cursor, str(user["id"]), currency)
                if before < total_stake:
                    return jsonify({"error":"insufficient_score","balance":before,"required":total_stake,
                                    "message":"残高が足りないよ。必要額は"+currency+format(total_stake,",")+"。"}), 400
                after = before - total_stake + payout + vip_cashback
                web_hl_set_score(cursor, str(user["id"]), after, currency)
    except Exception:
        app.logger.exception("Roulette balance settlement failed")
        return jsonify({"error":"database_error","message":"残高の更新に失敗したよ。"}), 503

    record_coin({
        "type": "web_roulette",
        "user_id": str(user["id"]),
        "bets": bets,
        "number": landed,
        "color": color,
        "stake": total_stake,
        "payout": payout,
        "vip_cashback": vip_cashback,
        "is_vip": is_vip,
        "before": before,
        "after": after,
        "net_change": after - before,
        "source": "web",
    })
    schedule_web_coin_log(
        {**user, "currency": currency}, "ルーレット", "プレイ精算", after - before, before, after,
        f"出目: {landed} ({color}) / 投入: {total_stake:,} score / 払い戻し: {payout:,} score / VIP還元: {vip_cashback:,} score / 純増減: {after - before:+,} score / 賭け数: {len(bets)}",
        payout=int(payout)
    )
    return jsonify({
        "ok": True,
        "number": landed,
        "color": color,
        "total_stake": total_stake,
        "total_payout": payout,
        "net_change": after - before,
        "balance": after,
        "currency": currency,
        "winning_bets": winning,
    })



@app.route("/coinflip")
def web_coinflip_page():
    response = send_from_directory(str(WEB_DIR), "coinflip.html", max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/coinflip/state")
def web_coinflip_state():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    currency = request.args.get("currency", "$")
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    try:
        if currency == "$":
            score = web_read_score(user["id"])
        else:
            score = web_read_owo_score(user["id"])
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_limits (
                        user_id TEXT NOT NULL, currency TEXT NOT NULL,
                        last_bet BIGINT NOT NULL, last_won BOOLEAN NOT NULL DEFAULT TRUE,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, currency))
                """)
                cursor.execute("SELECT last_bet,last_won FROM web_coinflip_limits WHERE user_id=? AND currency=?",
                               (str(user["id"]), currency))
                row = cursor.fetchone()
        return jsonify({"balance": score, "previous_bet": int(row[0]) if row else None,
                        "previous_won": bool(row[1]) if row else None, "payout_multiplier": 1.95,
                        "max_bet": 1000000})
    except Exception:
        app.logger.exception("Coinflip state failed")
        return jsonify({"error": "database_unavailable"}), 503


@app.route("/api/coinflip/play", methods=["POST"])
def web_coinflip_play():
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
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503

    outcome = secrets.choice(("heads", "tails"))
    won = outcome == choice
    payout = int(bet * 1.95) if won else 0
    user_id = str(user["id"])
    payout, vip_cashback, is_vip = web_vip_adjust_settlement(user_id, bet, payout)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_limits (
                        user_id TEXT NOT NULL, currency TEXT NOT NULL,
                        last_bet BIGINT NOT NULL, last_won BOOLEAN NOT NULL DEFAULT TRUE,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, currency))
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_rounds (
                        round_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
                        currency TEXT NOT NULL, bet BIGINT NOT NULL,
                        choice TEXT NOT NULL, outcome TEXT NOT NULL,
                        payout BIGINT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)
                """)
                cursor.execute("SELECT last_bet,last_won FROM web_coinflip_limits WHERE user_id=? AND currency=?",
                               (user_id, currency))
                limit_row = cursor.fetchone()
                if currency == "$":
                    cursor.execute("INSERT INTO bot_json_data (data_key,payload) VALUES (?,'{}') ON CONFLICT (data_key) DO NOTHING",
                                   (SCORE_DATA_KEY,))
                    cursor.execute("SELECT COALESCE((json_extract(payload, '$.' || json_quote(?))),0) FROM bot_json_data WHERE data_key=?",
                                   (user_id, SCORE_DATA_KEY))
                    current = int(cursor.fetchone()[0] or 0)
                else:
                    cursor.execute("INSERT INTO web_owo_balances (user_id,balance) VALUES (?,0) ON CONFLICT (user_id) DO NOTHING",
                                   (user_id,))
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (user_id,))
                    current = int(cursor.fetchone()[0])

                if current < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りないよ。"}), 400

                new_score = current - bet + payout + vip_cashback
                if currency == "$":
                    cursor.execute("""
                        UPDATE bot_json_data SET payload=json_set(COALESCE(payload,'{}'),
                            '$.' || json_quote(?),?) WHERE data_key=?
                    """, (user_id, new_score, SCORE_DATA_KEY))
                else:
                    cursor.execute("UPDATE web_owo_balances SET balance=? WHERE user_id=?", (new_score, user_id))

                cursor.execute("""
                    INSERT INTO web_coinflip_limits (user_id,currency,last_bet,last_won,updated_at)
                    VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id,currency) DO UPDATE
                    SET last_bet=EXCLUDED.last_bet,last_won=EXCLUDED.last_won,updated_at=CURRENT_TIMESTAMP
                """, (user_id, currency, bet, won))
                cursor.execute("""
                    INSERT INTO web_coinflip_rounds (user_id,currency,bet,choice,outcome,payout)
                    VALUES (?,?,?,?,?,?)
                """, (user_id, currency, bet, choice, outcome, payout))
            connection.commit()

        net = payout + vip_cashback - bet
        log_user = {"id": user_id, "username": str(user.get("username") or user_id), "currency": currency}
        detail = (f"BET：{bet:,} {currency}\n予想：{'表' if choice == 'heads' else '裏'}\n"
                  f"結果：{'表' if outcome == 'heads' else '裏'}\n配当：{payout:,} {currency}")
        schedule_web_coin_log(log_user, "COIN FLIP", "WIN" if won else "LOSS",
                              net, current, new_score, detail, payout=payout)
        return jsonify({"ok": True, "outcome": outcome, "won": won, "bet": bet,
                        "payout": payout, "vip_cashback": vip_cashback, "is_vip": is_vip, "net": net, "balance": new_score, "multiplier": 1.95})
    except Exception:
        app.logger.exception("Coinflip play failed")
        return jsonify({"error": "play_failed", "message": "プレイ処理に失敗したよ。残高を確認してね。"}), 503


@app.route("/logout", methods=["POST"])
def web_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/win-feed")
def web_api_win_feed():
    if not TURSO_DATABASE_URL:
        return jsonify({"entries": []})
    try:
        limit = max(1, min(50, int(request.args.get("limit", "20"))))
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_game_activity (
                        activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        game_name TEXT NOT NULL,
                        currency TEXT NOT NULL,
                        bet BIGINT NOT NULL DEFAULT 0,
                        win_amount BIGINT NOT NULL DEFAULT 0,
                        net_result BIGINT NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                ensure_column(cursor, "web_game_activity", "activity_id INTEGER")
                ensure_column(cursor, "web_game_activity", "user_id TEXT NOT NULL DEFAULT ''")
                ensure_column(cursor, "web_game_activity", "display_name TEXT NOT NULL DEFAULT 'Player'")
                ensure_column(cursor, "web_game_activity", "game_name TEXT NOT NULL DEFAULT 'GAME'")
                ensure_column(cursor, "web_game_activity", "currency TEXT NOT NULL DEFAULT 'MTC'")
                ensure_column(cursor, "web_game_activity", "bet BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "win_amount BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "net_result BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP")
                cursor.execute("""
                    SELECT display_name, game_name, currency, bet, win_amount,
                           created_at, net_result
                    FROM web_game_activity
                    WHERE net_result > 0 AND UPPER(currency) = 'OWO'
                    ORDER BY created_at DESC, activity_id DESC
                    LIMIT ?
                """, (limit,))
                rows = cursor.fetchall()
        return jsonify({"entries": [{
            "display_name": row[0], "game": row[1], "currency": row[2],
            "bet": int(row[3]), "win_amount": int(row[4]),
            "created_at": to_isoformat(row[5]), "net_result": int(row[6])
        } for row in rows]})
    except Exception:
        app.logger.exception("Could not load shared WIN FEED")
        return jsonify({"error": "win_feed_unavailable"}), 503


@app.route("/api/win-feed/stream")
def web_api_win_feed_stream():
    def events():
        while True:
            yield "event: refresh\ndata: {}\n\n"
            __import__("time").sleep(8)
    return Response(events(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})



# ==================================================
# CHICKEN ROAD — Mbot Web virtual-score game
# ==================================================
CHICKEN_ROAD_DIFFICULTIES = {
    "easy": {"fail_prob": 0.08, "multipliers": [1.03,1.07,1.12,1.17,1.23,1.29,1.36,1.44,1.53,1.63,1.75,1.88,2.04,2.22,2.45,2.72,3.06,3.50,4.08,4.90]},
    "medium": {"fail_prob": 0.16, "multipliers": [1.12,1.28,1.47,1.70,1.98,2.33,2.76,3.31,4.03,4.98,6.26,8.05,10.60,14.40,20.30,30.10,47.50,81.00,152.00,320.00]},
    "hard": {"fail_prob": 0.25, "multipliers": [1.25,1.62,2.12,2.82,3.80,5.20,7.25,10.30,14.90,22.10,33.80,53.50,88.00,152.00,278.00,540.00,1140.00,2650.00]},
    "hardcore": {"fail_prob": 0.40, "multipliers": [1.60,2.65,4.50,7.80,13.80,25.00,46.50,89.00,176.00,360.00,765.00,1700.00,4000.00,10000.00]},
}

def chicken_multiplier_for_round(difficulty, steps):
    steps = max(0, int(steps))
    config = CHICKEN_ROAD_DIFFICULTIES.get(difficulty)
    if config and steps:
        return config["multipliers"][min(steps, len(config["multipliers"])) - 1]
    return round(1 + steps * .22, 2)

def chicken_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_chicken_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
            currency TEXT NOT NULL, bet BIGINT NOT NULL, steps INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
    """)
    ensure_column(cursor, "web_chicken_rounds", "difficulty TEXT NOT NULL DEFAULT 'legacy'")
    cursor.execute("""CREATE UNIQUE INDEX IF NOT EXISTS web_chicken_one_active
        ON web_chicken_rounds(user_id,currency) WHERE status='active'""")

def chicken_currency(user, requested=None):
    if requested in ("MTC", "OWO"):
        return requested
    prefs = web_get_preferences(str(user["id"]))
    return "OWO" if prefs.get("currency") == "OWO" else "MTC"

@app.get("/api/chicken/state")
def api_chicken_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required"}), 401
    currency = chicken_currency(user, request.args.get("currency"))
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (str(user["id"]),))
                row = cursor.fetchone()
                if row:
                    currency = row[3]
                score = excavation_read_score(cursor, str(user["id"]), currency)
            connection.commit()
        active = {"round_id":int(row[0]),"bet":int(row[1]),"steps":int(row[2]),
                  "currency":row[3],"difficulty":row[4],
                  "multiplier":chicken_multiplier_for_round(row[4],row[2])} if row else None
        return jsonify({"balance":score,"currency":currency,"active":active})
    except Exception:
        app.logger.exception("Chicken state failed")
        return jsonify({"error":"state_unavailable"}),503

@app.post("/api/chicken/start")
def api_chicken_start():
    user = session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    data = request.get_json(silent=True) or {}
    currency = chicken_currency(user, data.get("currency"))
    difficulty = str(data.get("difficulty") or "legacy")
    if difficulty not in ("legacy", *CHICKEN_ROAD_DIFFICULTIES.keys()):
        return jsonify({"error":"invalid_difficulty","message":"難易度を確認してね。"}),400
    try:
        bet = int(data.get("bet"))
    except (TypeError,ValueError):
        return jsonify({"error":"invalid_bet","message":"BETを確認してね。"}),400
    if bet < 1 or bet > 1000000:
        return jsonify({"error":"invalid_bet","message":"BETは1〜1,000,000で指定してね。"}),400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT ?",(uid,))
                cursor.execute("SELECT 1 FROM web_chicken_rounds WHERE user_id=? AND status='active' LIMIT 1",(uid,))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error":"active_round","message":"進行中のゲームがあるよ。"}),409
                score = excavation_read_score(cursor,uid,currency,lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error":"insufficient_balance","message":"選択した通貨の残高が足りないよ。"}),400
                excavation_write_score(cursor,uid,currency,score-bet)
                cursor.execute("INSERT INTO web_chicken_rounds(user_id,currency,bet,difficulty) VALUES(?,?,?,?) RETURNING round_id",(uid,currency,bet,difficulty))
                rid = int(cursor.fetchone()[0])
            connection.commit()
        schedule_web_coin_log({**user, "currency": currency},"CHICKEN ROAD","BET",-bet,score,score-bet,f"Currency: {currency} / BET: {bet:,}",0)
        return jsonify({"ok":True,"round_id":rid,"balance":score-bet,"currency":currency})
    except sqlite3.IntegrityError:
        return jsonify({"error":"active_round","message":"進行中のゲームがあるよ。"}),409
    except Exception:
        app.logger.exception("Chicken start failed")
        return jsonify({"error":"start_failed","message":"ゲームを開始できなかったよ。"}),503

@app.post("/api/chicken/step")
def api_chicken_step():
    import random
    user = session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1",(uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error":"no_round","message":"先にBETしてスタートしてね。"}),409
                rid,bet,steps,currency,difficulty = int(row[0]),int(row[1]),int(row[2])+1,row[3],row[4]
                config = CHICKEN_ROAD_DIFFICULTIES.get(difficulty)
                crashed = (random.random() < config["fail_prob"]) if config else (random.random() < min(.10+(steps-1)*.055,.72))
                cursor.execute("UPDATE web_chicken_rounds SET steps=?,status=?,finished_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END WHERE round_id=?",(steps,"lost" if crashed else "active",crashed,rid))
                score = excavation_read_score(cursor,uid,currency)
                if crashed:
                    record_web_game_activity(cursor,user,"CHICKEN ROAD",currency,bet,0,-bet)
                multiplier = chicken_multiplier_for_round(difficulty,steps)
            connection.commit()
        return jsonify({"ok":True,"balance":score,"steps":steps,"multiplier":multiplier,"crashed":crashed,"currency":currency})
    except Exception:
        app.logger.exception("Chicken step failed")
        return jsonify({"error":"step_failed","message":"進行に失敗したよ。"}),503

@app.post("/api/chicken/cashout")
def api_chicken_cashout():
    user = session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1",(uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error":"no_round","message":"キャッシュアウトできるゲームがないよ。"}),409
                rid,bet,steps,currency,difficulty = int(row[0]),int(row[1]),int(row[2]),row[3],row[4]
                config = CHICKEN_ROAD_DIFFICULTIES.get(difficulty)
                if steps < 1:
                    connection.rollback()
                    return jsonify({"error":"no_safe_step","message":"まだ進んでいないよ。"}),409
                multiplier = chicken_multiplier_for_round(difficulty,steps)
                payout = int(round(bet*multiplier))
                score = excavation_read_score(cursor,uid,currency,lock=True)
                excavation_write_score(cursor,uid,currency,score+payout)
                cursor.execute("UPDATE web_chicken_rounds SET status='cashed_out',finished_at=CURRENT_TIMESTAMP WHERE round_id=?",(rid,))
                record_web_game_activity(cursor,user,"CHICKEN ROAD",currency,bet,payout,payout-bet)
            connection.commit()
        schedule_web_coin_log({**user, "currency": currency},"CHICKEN ROAD","CASH OUT",payout,score,score+payout,f"Currency: {currency} / BET: {bet:,} / STEP: {steps} / MULTIPLIER: {multiplier:.2f}x",payout)
        return jsonify({"ok":True,"balance":score+payout,"payout":payout,"multiplier":multiplier,"currency":currency})
    except Exception:
        app.logger.exception("Chicken cashout failed")
        return jsonify({"error":"cashout_failed","message":"精算に失敗したよ。"}),503



# ==================================================
# CHICKEN CLASSIC ROAD — OWO score wallet API
# ==================================================
def classic_road_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_classic_road_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'OWO',
            bet BIGINT NOT NULL,
            steps INTEGER NOT NULL DEFAULT 0,
            coins INTEGER NOT NULL DEFAULT 0,
            difficulty TEXT NOT NULL DEFAULT 'easy',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
    """)
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS web_classic_road_one_active ON web_classic_road_rounds(user_id) WHERE status='active'")

def classic_road_multiplier(steps, coins, difficulty):
    gains = {
        "easy": (0.055, 0.065),
        "medium": (0.095, 0.115),
        "hard": (0.165, 0.195),
        "hardcore": (0.285, 0.325),
    }
    step_gain, coin_gain = gains.get(str(difficulty).lower(), gains["easy"])
    return round(1.0 + max(0, int(steps)) * step_gain + max(0, int(coins)) * coin_gain, 2)

@app.get("/api/classic-road/state")
def api_classic_road_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                score = excavation_read_score(cursor, uid, "OWO")
                cursor.execute("SELECT round_id,bet,steps,coins,difficulty FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
            connection.commit()
        active = None
        if row:
            active = {"round_id": int(row[0]), "bet": int(row[1]), "steps": int(row[2]), "coins": int(row[3]), "difficulty": row[4], "multiplier": classic_road_multiplier(row[2], row[3], row[4])}
        return jsonify({"ok": True, "balance": score, "currency": "OWO", "active": active})
    except Exception:
        app.logger.exception("Classic Road state failed")
        return jsonify({"ok": False, "error": "state_unavailable", "message": "OWO残高を取得できませんでした。"}), 503

@app.post("/api/classic-road/start")
def api_classic_road_start():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    data = request.get_json(silent=True) or {}
    try:
        bet = int(data.get("bet"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_bet", "message": "BETを確認してね。"}), 400
    difficulty = str(data.get("difficulty") or "easy").lower()
    if bet < 1 or bet > 1000000 or difficulty not in ("easy", "medium", "hard", "hardcore"):
        return jsonify({"ok": False, "error": "invalid_bet", "message": "BETまたは難易度が正しくありません。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT ?", (uid,))
                cursor.execute("SELECT 1 FROM web_classic_road_rounds WHERE user_id=? AND status='active' LIMIT 1", (uid,))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"ok": False, "error": "active_round", "message": "進行中のゲームがあるよ。"}), 409
                score = excavation_read_score(cursor, uid, "OWO", lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance", "message": "OWO残高が足りません。"}), 400
                excavation_write_score(cursor, uid, "OWO", score - bet)
                cursor.execute("INSERT INTO web_classic_road_rounds(user_id,bet,difficulty) VALUES(?,?,?) RETURNING round_id", (uid, bet, difficulty))
                round_id = int(cursor.fetchone()[0])
            connection.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "BET", -bet, score, score-bet, f"Currency: OWO / BET: {bet:,}", 0)
        return jsonify({"ok": True, "round_id": round_id, "balance": score-bet, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road start failed")
        return jsonify({"ok": False, "error": "start_failed", "message": "BETを開始できませんでした。"}), 503

@app.post("/api/classic-road/step")
def api_classic_road_step():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    try:
        coins = max(0, min(100000, int(data.get("coins", 0))))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_coins"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT round_id,steps,coins,difficulty FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_round", "message": "進行中のゲームがありません。"}), 409
                rid, steps, old_coins, difficulty = int(row[0]), int(row[1])+1, int(row[2]), row[3]
                coins = max(old_coins, coins)
                multiplier = classic_road_multiplier(steps, coins, difficulty)
                cursor.execute("UPDATE web_classic_road_rounds SET steps=?,coins=? WHERE round_id=?", (steps, coins, rid))
                score = excavation_read_score(cursor, uid, "OWO")
            connection.commit()
        return jsonify({"ok": True, "steps": steps, "coins": coins, "multiplier": multiplier, "balance": score})
    except Exception:
        app.logger.exception("Classic Road step failed")
        return jsonify({"ok": False, "error": "step_failed", "message": "進行を保存できませんでした。"}), 503

@app.post("/api/classic-road/cashout")
def api_classic_road_cashout():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    uid = str(user["id"])
    try:
        coins = max(0, min(100000, int(data.get("coins", 0))))
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,coins,difficulty FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_round", "message": "精算できるゲームがありません。"}), 409
                rid, bet, steps, old_coins, difficulty = int(row[0]), int(row[1]), int(row[2]), int(row[3]), row[4]
                coins = max(old_coins, coins)
                if steps < 1:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_safe_step", "message": "1歩以上進んでから回収してね。"}), 409
                multiplier = classic_road_multiplier(steps, coins, difficulty)
                payout = int(round(bet * multiplier))
                score = excavation_read_score(cursor, uid, "OWO", lock=True)
                excavation_write_score(cursor, uid, "OWO", score + payout)
                cursor.execute("UPDATE web_classic_road_rounds SET coins=?,status='cashed_out',finished_at=CURRENT_TIMESTAMP WHERE round_id=?", (coins, rid))
                record_web_game_activity(cursor, user, "CHICKEN CLASSIC ROAD", "OWO", bet, payout, payout-bet)
            connection.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "CASH OUT", payout, score, score+payout, f"Currency: OWO / BET: {bet:,} / STEP: {steps} / COINS: {coins} / MULTIPLIER: {multiplier:.2f}x", payout)
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "multiplier": multiplier, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road cashout failed")
        return jsonify({"ok": False, "error": "cashout_failed", "message": "精算に失敗しました。"}), 503

@app.post("/api/classic-road/forfeit")
def api_classic_road_forfeit():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_round", "message": "精算するゲームがありません。"}), 409
                rid, bet, steps = int(row[0]), int(row[1]), int(row[2])
                score = excavation_read_score(cursor, uid, "OWO")
                cursor.execute("UPDATE web_classic_road_rounds SET status='lost',finished_at=CURRENT_TIMESTAMP WHERE round_id=?", (rid,))
            connection.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "LOSE", 0, score, score, f"Currency: OWO / BET: {bet:,} / STEP: {steps}", 0)
        return jsonify({"ok": True, "balance": score, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road forfeit failed")
        return jsonify({"ok": False, "error": "forfeit_failed", "message": "BETの精算に失敗しました。"}), 503


def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# ==========================================
# ブラックジャック関連機能（ダブルダウン・終了ログ対応完全版）
# ==========================================

from PIL import Image
from io import BytesIO
import os
import random
import asyncio
import discord

# ==========================================
# 設定
# ==========================================

BJ_TIMEOUT = 300

active_blackjack_users = set()

# ==========================================
# 金額表示
# ==========================================

def bj_money(amount):
    return f"MTC {amount:,}"


def bj_money_change(amount):
    if amount > 0:
        return f"+MTC {amount:,}"
    elif amount < 0:
        return f"-MTC {abs(amount):,}"
    return "±MTC 0"


# ==========================================
# カード画像
# ==========================================

def get_card_image_path(suit, value):

    if suit == "back":
        return "cards/IMG_0678.png"

    if suit == "joker":
        return "cards/IMG_0677.png"

    suit_offsets = {
        "spade": 625,
        "club": 638,
        "diamond": 651,
        "heart": 664
    }

    if suit in suit_offsets:

        val_map = {
            "A": 1,
            "J": 11,
            "Q": 12,
            "K": 13
        }

        if isinstance(value, str) and value.upper() in val_map:
            val = val_map[value.upper()]
        else:
            val = int(value)

        file_num = suit_offsets[suit] + (val - 1)

        return f"cards/IMG_{file_num:04d}.png"

    return "cards/IMG_0678.png"


# ==========================================
# ブラックジャック用カスタム絵文字
# ==========================================

BJ_EMOJI_GUILD_SPLITS = {
    1573260159403294793: range(625, 652),
    1573260415474073660: range(652, 679),
}
BJ_EMOJI_MAP_FILE = Path(os.getenv("DATA_DIR", ".")) / "bj_emoji_map.json"
BJ_EMOJI_DONE_FILE = Path(os.getenv("DATA_DIR", ".")) / "bj_emoji_registration_done.json"
bj_emoji_map = load_json(BJ_EMOJI_MAP_FILE, {})
bj_emoji_registration_done = load_json(BJ_EMOJI_DONE_FILE, False)


def get_bj_emoji(file_number):
    data = bj_emoji_map.get(str(int(file_number)))
    if not isinstance(data, dict):
        return None
    emoji_id = data.get("id")
    emoji_name = data.get("name")
    if not emoji_id or not emoji_name:
        return None
    return f"<:{emoji_name}:{emoji_id}>"


# ユーザーが登録した54枚のカード絵文字（A〜K × 4スート + 裏面 + ジョーカー）
USER_CARD_EMOJIS = {
    ("s", 1): "<:s1:1573305697343373383>",
    ("s", 2): "<:s2:1573305750543925348>",
    ("s", 3): "<:s3:1573305820261777509>",
    ("s", 4): "<:s4:1573305883780456590>",
    ("s", 5): "<:s5:1573305934590124132>",
    ("s", 6): "<:s6:1573305990915563700>",
    ("s", 7): "<:s7:1573306049010733086>",
    ("s", 8): "<:s8:1573306098960564264>",
    ("s", 9): "<:s9:1573306153524265101>",
    ("s", 10): "<:s10:1573306233044078723>",
    ("s", 11): "<:s11:1573306310282317834>",
    ("s", 12): "<:s12:1573306431963402341>",
    ("s", 13): "<:s13:1573306500405788732>",
    ("q", 1): "<:q1:1573306572371796178>",
    ("q", 2): "<:q2:1573311234126909440>",
    ("q", 3): "<:q3:1573306687425880154>",
    ("q", 4): "<:q4:1573306747928445020>",
    ("q", 5): "<:q5:1573306791083646976>",
    ("q", 6): "<:q6:1573306838106112120>",
    ("q", 7): "<:q7:1573306889347928084>",
    ("q", 8): "<:q8:1573306947950616666>",
    ("q", 9): "<:q9:1573307010114650272>",
    ("q", 10): "<:q10:1573307074467729490>",
    ("q", 11): "<:q11:1573307125554483232>",
    ("q", 12): "<:q12:1573307177538551818>",
    ("q", 13): "<:q13:1573307197281140796>",
    ("d", 1): "<:d1:1573307226851123200>",
    ("d", 2): "<:d2:1573307256320295093>",
    ("d", 3): "<:d3:1573307278390595644>",
    ("d", 4): "<:d4:1573307314524651550>",
    ("d", 5): "<:d5:1573307510272823366>",
    ("d", 6): "<:d6:1573307556506378321>",
    ("d", 7): "<:d7:1573307593278095360>",
    ("d", 8): "<:d8:1573307633065140285>",
    ("d", 9): "<:d9:1573307668293099663>",
    ("d", 10): "<:d10:1573307710038876230>",
    ("d", 11): "<:d11:1573307736949792819>",
    ("d", 12): "<:d12:1573307758416236595>",
    ("d", 13): "<:d13:1573307802070286357>",
    ("h", 1): "<:h1:1573307852641009775>",
    ("h", 2): "<:h2:1573307891165823046>",
    ("h", 3): "<:h3:1573307936812306492>",
    ("h", 4): "<:h4:1573307982782013550>",
    ("h", 5): "<:h5:1573308007490781245>",
    ("h", 6): "<:h6:1573308050717020250>",
    ("h", 7): "<:h7:1573308077074284645>",
    ("h", 8): "<:h8:1573308111828033717>",
    ("h", 9): "<:h9:1573308130127904888>",
    ("h", 10): "<:h10:1573308159081185320>",
    ("h", 11): "<:h11:1573308191679184906>",
    ("h", 12): "<:h12:1573309679826763959>",
    ("h", 13): "<:h13:1573309699334344754>",
    ("back", 0): "<:back:1573309763108864010>",
    ("joker", 0): "<:jk:1573309728816242791>",
}

def get_card_emoji(suit, value):
    """登録済みの54個のカスタム絵文字からカード表示を取得する。"""
    if suit in ("back", "joker"):
        return USER_CARD_EMOJIS.get((suit, 0))
    value_map = {"A": 1, "J": 11, "Q": 12, "K": 13}
    try:
        rank = value_map.get(str(value).upper(), int(value) if str(value).isdigit() else None)
    except (TypeError, ValueError):
        rank = None
    suit_map = {
        "spade": "s",
        "club": "q",
        "diamond": "d",
        "heart": "h",
        "s": "s",
        "q": "q",
        "d": "d",
        "h": "h",
    }
    emoji_suit = suit_map.get(str(suit).lower())
    if emoji_suit is None or rank is None:
        return None
    return USER_CARD_EMOJIS.get((emoji_suit, rank))


def prepare_bj_emoji_image(path):
    """カード全体を切らずに透明背景の128x128絵文字画像へ収める。"""
    if not os.path.exists(path):
        raise FileNotFoundError(f"カード画像が見つかりません: {path}")

    with Image.open(path) as source:
        card = source.convert("RGBA")
        resampling = getattr(Image, "Resampling", Image)
        card.thumbnail((112, 112), resampling.LANCZOS)
        # 余白は完全な透明にし、カード画像の見た目はそのまま残す。
        canvas = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        x = (128 - card.width) // 2
        y = (128 - card.height) // 2
        canvas.alpha_composite(card, (x, y))
        buffer = BytesIO()
        canvas.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


@app_commands.guilds(
    discord.Object(id=1573260159403294793),
    discord.Object(id=1573260415474073660),
)
@bot.tree.command(
    name="bj-emoji-register",
    description="ブラックジャックのカード絵文字54個を2つのサーバーに登録する（一度だけ）",
)
async def register_bj_emojis(interaction: discord.Interaction):
    if interaction.guild is None or interaction.guild.id not in BJ_EMOJI_GUILD_SPLITS:
        await interaction.response.send_message(
            "このコマンドは指定された2つのサーバーでのみ使えます。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    target_guilds = {}
    prepared = {}
    try:
        # 登録前に両サーバーの権限・空き枠・全画像をまとめて確認する
        for guild_id, file_numbers in BJ_EMOJI_GUILD_SPLITS.items():
            guild = bot.get_guild(guild_id)
            if guild is None:
                raise RuntimeError(f"Botがサーバー {guild_id} に参加していません。")

            bot_member = guild.get_member(bot.user.id) if bot.user else None
            if bot_member is None or not bot_member.guild_permissions.manage_emojis_and_stickers:
                raise RuntimeError(
                    f"サーバー {guild_id} でBotに「絵文字とスタンプの管理」権限がありません。"
                )

            wanted_names = {f"bj_{number}" for number in file_numbers}
            existing = {
                emoji.name: emoji
                for emoji in guild.emojis
                if emoji.name in wanted_names
            }
            missing = [
                number for number in file_numbers
                if f"bj_{number}" not in existing
            ]
            available = guild.emoji_limit - len(guild.emojis)
            if len(missing) > available:
                raise RuntimeError(
                    f"サーバー {guild_id} の空き枠不足。必要: {len(missing)}個 / 空き: {available}個"
                )

            target_guilds[guild_id] = (guild, existing)
            for number in file_numbers:
                prepared[number] = prepare_bj_emoji_image(
                    f"cards/IMG_{number:04d}.png"
                )

    except Exception as error:
        await interaction.edit_original_response(
            content=f"登録前チェックで停止したよ。\n{error}"
        )
        return

    new_map = dict(bj_emoji_map)
    completed = 0
    failed = []
    total = sum(len(numbers) for numbers in BJ_EMOJI_GUILD_SPLITS.values())

    for guild_id, file_numbers in BJ_EMOJI_GUILD_SPLITS.items():
        guild, existing = target_guilds[guild_id]
        for number in file_numbers:
            name = f"bj_{number}"
            emoji = existing.get(name)

            if emoji is None:
                # 一時的なDiscord側エラーだけ最大3回まで再試行する。
                for attempt in range(3):
                    try:
                        emoji = await guild.create_custom_emoji(
                            name=name,
                            image=prepared[number],
                            reason="ブラックジャック用カード絵文字の一括登録",
                        )
                        break
                    except discord.HTTPException as error:
                        if error.status not in (500, 502, 503, 504) or attempt == 2:
                            failed.append(f"{name}: {error}")
                            break
                        await asyncio.sleep(1.5 * (attempt + 1))
                    except Exception as error:
                        failed.append(f"{name}: {error}")
                        break

            if emoji is not None:
                new_map[str(number)] = {
                    "guild_id": guild_id,
                    "id": emoji.id,
                    "name": emoji.name,
                }
                completed += 1

            # 3個ごとに進捗を更新。大量の編集リクエストも避ける。
            if completed % 3 == 0 or completed == total or (number == list(file_numbers)[-1]):
                status = f"絵文字登録中：{completed}/{total}個"
                if failed:
                    status += f"\n失敗：{len(failed)}個（最後まで続けるよ）"
                try:
                    await interaction.edit_original_response(content=status)
                except discord.HTTPException:
                    pass

        # サーバーごとに途中経過を保存し、失敗時も成功分を失わない
        save_json(BJ_EMOJI_MAP_FILE, new_map)

    bj_emoji_map.clear()
    bj_emoji_map.update(new_map)

    if not failed and completed == total:
        save_json(BJ_EMOJI_DONE_FILE, True)
        bj_emoji_registration_done = True
        # スラッシュコマンドは起動時のグローバル同期に一本化。ここでは再同期しない。
        await interaction.edit_original_response(
            content=(
                f"登録完了！ {completed}/{total}個\n"
                "サーバー①：27個\nサーバー②：27個"
            )
        )
    else:
        save_json(BJ_EMOJI_DONE_FILE, False)
        bj_emoji_registration_done = False
        detail = "\n".join(failed[:12])
        await interaction.edit_original_response(
            content=(
                f"登録処理終了：成功 {completed}/{total}個、失敗 {len(failed)}個。\n"
                "成功したIDは保存済み。もう一度コマンドを実行すると、残りだけ登録するよ。\n"
                + detail
            )[:1900]
        )


@app_commands.guilds(
    discord.Object(id=1573260159403294793),
    discord.Object(id=1573260415474073660),
)
@bot.tree.command(
    name="bj-emoji-delete",
    description="ブラックジャック用のカード絵文字54個を両サーバーから削除する",
)
async def delete_bj_emojis(interaction: discord.Interaction):
    if interaction.guild is None or interaction.guild.id not in BJ_EMOJI_GUILD_SPLITS:
        await interaction.response.send_message(
            "このコマンドは指定された2つのサーバーでのみ使えます。",
            ephemeral=True,
        )
        return

    if interaction.user.id != OWNER_USER_ID:
        await interaction.response.send_message(
            "この操作はBot所有者だけが実行できます。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    deleted = 0
    errors = []

    for guild_id, file_numbers in BJ_EMOJI_GUILD_SPLITS.items():
        guild = bot.get_guild(guild_id)
        if guild is None:
            errors.append(f"サーバー {guild_id}: Botが参加していません")
            continue

        bot_member = guild.get_member(bot.user.id) if bot.user else None
        if bot_member is None or not bot_member.guild_permissions.manage_emojis_and_stickers:
            errors.append(f"サーバー {guild_id}: Botに絵文字管理権限がありません")
            continue

        target_names = {f"bj_{number}" for number in file_numbers}
        for emoji in list(guild.emojis):
            if emoji.name not in target_names:
                continue
            try:
                await emoji.delete(reason="ブラックジャックカード絵文字の透明背景版へ入れ替え")
                deleted += 1
            except Exception as error:
                errors.append(f"{guild.name}/{emoji.name}: {error}")

    # 登録済みIDを破棄し、透明背景版を再登録できる状態に戻す
    new_map = {
        key: value for key, value in bj_emoji_map.items()
        if not (str(key).isdigit() and 625 <= int(key) <= 678)
    }
    save_json(BJ_EMOJI_MAP_FILE, new_map)
    bj_emoji_map.clear()
    bj_emoji_map.update(new_map)
    save_json(BJ_EMOJI_DONE_FILE, False)
    bj_emoji_registration_done = False

    result = f"削除した絵文字: {deleted}/54個"
    if errors:
        result += "\n一部削除できなかったよ:\n" + "\n".join(errors[:8])
    else:
        result += "\n54個の登録枠を空けたよ。次に /bj-emoji-register を実行してね。"
    await interaction.followup.send(result[:1900], ephemeral=True)


# ==========================================
# 横並び画像作成
# ==========================================

def merge_horizontal(image_paths):

    try:

        if not image_paths:
            return None

        images = []

        for path in image_paths:

            if not os.path.exists(path):
                print(f"[BJ IMAGE ERROR] File not found: {path}")
                return None

            with Image.open(path) as source:
                images.append(source.convert("RGBA"))

        h = max(img.height for img in images)

        resized_images = []

        for img in images:

            if img.height != h:
                new_width = int(img.width * h / img.height)
                img = img.resize((new_width, h))

            resized_images.append(img)

        total_width = sum(img.width for img in resized_images)

        merged_img = Image.new(
            "RGBA",
            (total_width, h),
            (0, 0, 0, 0)
        )

        x_offset = 0

        for img in resized_images:

            merged_img.paste(
                img,
                (x_offset, 0),
                img
            )

            x_offset += img.width

        return merged_img

    except Exception as e:

        print(f"[BJ HORIZONTAL ERROR] {e}")
        return None


# ==========================================
# 上下合体画像作成
# ==========================================

def create_bj_table_image(
    dealer_paths,
    player_paths,
    output_path
):

    try:

        img_dealer = merge_horizontal(dealer_paths)
        img_player = merge_horizontal(player_paths)

        if img_dealer is None or img_player is None:
            return None

        max_width = max(
            img_dealer.width,
            img_player.width
        )

        total_height = (
            img_dealer.height +
            img_player.height
        )

        table_img = Image.new(
            "RGBA",
            (max_width, total_height),
            (0, 0, 0, 0)
        )

        d_x = (max_width - img_dealer.width) // 2
        p_x = (max_width - img_player.width) // 2

        table_img.paste(
            img_dealer,
            (d_x, 0),
            img_dealer
        )

        table_img.paste(
            img_player,
            (p_x, img_dealer.height),
            img_player
        )

        os.makedirs("cards", exist_ok=True)

        # カード全体を従来表示の約1/3に縮小。背景は透明のまま維持する。
        display_size = (
            max(1, table_img.width // 3),
            max(1, table_img.height // 3),
        )
        table_img = table_img.resize(display_size, Image.Resampling.LANCZOS)

        table_img.save(output_path)

        return output_path

    except Exception as e:

        print(f"[BJ TABLE ERROR] {e}")
        return None


# ==========================================
# 手札合計計算
# ==========================================

def calculate_hand(hand):

    score = 0
    aces = 0

    for card in hand:

        val = card["val"]

        if val in ["J", "Q", "K"]:
            score += 10

        elif val == "A":
            score += 11
            aces += 1

        else:
            score += int(val)

    while score > 21 and aces > 0:
        score -= 10
        aces -= 1

    return score


# ==========================================
# ブラックジャック判定
# ==========================================

def is_blackjack(hand):

    if len(hand) != 2:
        return False

    values = [card["val"] for card in hand]

    has_ace = "A" in values

    has_ten = any(
        val in ["10", "J", "Q", "K"]
        for val in values
    )

    return has_ace and has_ten


# ==========================================
# ブラックジャック画面
# ==========================================

class BlackjackView(discord.ui.View):

    def __init__(
        self,
        ctx,
        deck,
        player_hand,
        dealer_hand,
        bet
    ):

        super().__init__(timeout=BJ_TIMEOUT)

        self.ctx = ctx
        self.deck = deck

        self.player_hand = player_hand
        self.dealer_hand = dealer_hand

        # 元の賭け金
        self.original_bet = bet

        # 現在の合計賭け金
        self.bet = bet

        self.message = None
        self.lock = asyncio.Lock()

        self.game_over = False
        self.settled = False

        self.user_id = ctx.author.id

        # ダブルダウン使用済みか
        self.doubled_down = False

        # 最初の2枚の状態でのみ使用可能
        self.can_double_down = True

        # ログ二重送信防止
        self.log_sent = False

        self.image_path = f"cards/bj_table_{id(self)}.png"
        game_settings = get_server_settings(ctx.guild.id if ctx.guild else None)
        self.card_mode = game_settings.get("bj_card_mode", "emoji")

    # --------------------------------------
    # 勝敗決済
    # --------------------------------------

    def settle_game(self, outcome):

        if self.settled:
            return 0, 0

        if outcome == "bj":

            # ブラックジャック：2.5倍返却
            returned = self.bet * 5 // 2

        elif outcome == "win":

            # 通常勝利：2倍返却
            returned = self.bet * 2

        elif outcome == "push":

            # 引き分け：全額返却
            returned = self.bet

        else:

            # 敗北：返却なし
            returned = 0

        profit = returned - self.bet

        # 残高更新
        current_score = get_score(self.user_id)

        set_score(
            self.user_id,
            current_score + returned
        )

        # 残高更新成功後に決済済みにする
        self.settled = True

        active_blackjack_users.discard(self.user_id)

        return profit, returned

    # --------------------------------------
    # ゲーム終了処理
    # --------------------------------------

    def finish_game(self, result, outcome):

        if self.game_over:
            return

        profit, returned = self.settle_game(outcome)

        self.game_over = True

        self.can_double_down = False

        for child in self.children:
            child.disabled = True

        if outcome in ["win", "bj"]:
            color = discord.Color.green()

        elif outcome == "lose":
            color = discord.Color.red()

        else:
            color = discord.Color.light_grey()

        self.final_profit = profit
        self.final_returned = returned

        self.final_result = result
        self.final_color = color

    # --------------------------------------
    # 終了ログ送信
    # --------------------------------------

    async def send_bj_log(self):

        # 未決済・送信済みなら何もしない
        if self.log_sent or not self.settled:
            return

        self.log_sent = True

        try:

            channel = bot.get_channel(LOG_CHANNEL_ID)

            if channel is None:
                channel = await bot.fetch_channel(LOG_CHANNEL_ID)

            # プレイヤーの手札
            player_cards = ", ".join(
                f"{card['suit'].upper()} {card['val']}"
                for card in self.player_hand
            )

            # ディーラーの手札
            dealer_cards = ", ".join(
                f"{card['suit'].upper()} {card['val']}"
                for card in self.dealer_hand
            )

            hand_text = (
                f"**プレイヤー：** {player_cards} "
                f"({calculate_hand(self.player_hand)})\n"
                f"**ディーラー：** {dealer_cards} "
                f"({calculate_hand(self.dealer_hand)})"
            )

            # 決済後の残高
            score = get_score(self.user_id)

            embed = discord.Embed(
                title="🃏 ブラックジャック終了ログ",
                color=self.final_color
            )

            embed.add_field(
                name="ログ名",
                value=self.ctx.author.display_name,
                inline=False
            )

            embed.add_field(
                name="手札",
                value=hand_text,
                inline=False
            )

            embed.add_field(
                name="利益",
                value=bj_money_change(self.final_profit),
                inline=True
            )

            embed.add_field(
                name="返却",
                value=bj_money(self.final_returned),
                inline=True
            )

            embed.add_field(
                name="残高",
                value=bj_money(score),
                inline=True
            )

            if self.ctx.guild is not None:
                embed.add_field(
                    name="プレイしたサーバー",
                    value=f"{self.ctx.guild.name} (ID: {self.ctx.guild.id})",
                    inline=False,
                )

            await channel.send(embed=embed)

            # 勝利時は全ゲーム共通のCasino Win Logにも記録する。
            if self.final_profit > 0:
                await send_win_log(
                    self.ctx.guild,
                    self.ctx.author,
                    "BLACKJACK",
                    self.final_profit,
                    self.final_returned,
                    self.bet,
                    f"結果: {self.final_result}",
                )

        except Exception as e:

            print(f"[BJ LOG ERROR] {e}")

    # --------------------------------------
    # 山札確認
    # --------------------------------------

    def check_deck(self):

        if not self.deck:
            raise RuntimeError("山札がなくなりました。")

    # --------------------------------------
    # 操作できる人を制限
    # --------------------------------------

    async def interaction_check(self, interaction):

        if interaction.user.id == self.user_id:
            return True

        await interaction.response.send_message(
            "You cannot control another player's game.",
            ephemeral=True
        )

        return False

    # --------------------------------------
    # ディーラーの勝負処理
    # --------------------------------------

    def resolve_dealer(self):

        while calculate_hand(self.dealer_hand) < 17:

            self.check_deck()

            self.dealer_hand.append(
                self.deck.pop()
            )

        p_score = calculate_hand(self.player_hand)
        d_score = calculate_hand(self.dealer_hand)

        if d_score > 21:

            result = "DEALER BUSTS — YOU WIN! 🎉"
            outcome = "win"

        elif p_score > d_score:

            result = "YOU WIN! 🏆"
            outcome = "win"

        elif p_score < d_score:

            result = "YOU LOSE 😢"
            outcome = "lose"

        else:

            result = "PUSH 🤝"
            outcome = "push"

        self.finish_game(result, outcome)

    # --------------------------------------
    # 操作エラー表示
    # --------------------------------------

    async def send_error(self, interaction, message):

        try:

            await interaction.followup.send(
                message,
                ephemeral=True
            )

        except discord.HTTPException:
            pass

    # --------------------------------------
    # タイムアウト
    # --------------------------------------

    async def on_timeout(self):

        async with self.lock:

            if self.game_over:
                return

            self.finish_game(
                "TIMEOUT — BET FORFEITED",
                "lose"
            )

            # 終了ログ
            await self.send_bj_log()

            embed, files = self.create_embed_and_files(
                game_over=True
            )

            if self.message:

                try:

                    await self.message.edit(
                        embed=embed,
                        attachments=files,
                        view=self
                    )

                except discord.HTTPException as e:

                    print(f"[BJ TIMEOUT ERROR] {e}")

            self.stop()

    # ======================================
    # ヒット
    # ======================================

    @discord.ui.button(
        label="HIT",
        style=discord.ButtonStyle.green
    )
    async def hit(
        self,        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.defer()

        async with self.lock:

            if self.game_over:

                await self.send_error(
                    interaction,
                    "This game has ended."
                )
                return

            try:

                # ヒットしたらダブルダウン不可
                self.can_double_down = False
                self.double_down.disabled = True

                self.check_deck()

                self.player_hand.append(
                    self.deck.pop()
                )

                p_score = calculate_hand(
                    self.player_hand
                )

                if p_score > 21:

                    self.finish_game(
                        "BUST — YOU LOSE 😭",
                        "lose"
                    )

                # ゲーム終了時だけログ送信
                if self.game_over:
                    await self.send_bj_log()

                embed, files = self.create_embed_and_files(
                    game_over=self.game_over
                )

                await interaction.edit_original_response(
                    embed=embed,
                    attachments=files,
                    view=self
                )

                if self.game_over:
                    self.stop()

            except Exception as e:

                print(f"[BJ HIT ERROR] {e}")

                await self.send_error(
                    interaction,
                    "An error occurred."
                )

    # ======================================
    # スタンド    # ======================================

    @discord.ui.button(
        label="STAND",
        style=discord.ButtonStyle.blurple
    )
    async def stand(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.defer()

        async with self.lock:

            if self.game_over:

                await self.send_error(
                    interaction,
                    "This game has ended."
                )
                return

            try:

                # スタンドしたらダブルダウン不可
                self.can_double_down = False
                self.double_down.disabled = True

                self.resolve_dealer()

                # 終了ログ
                await self.send_bj_log()

                embed, files = self.create_embed_and_files(
                    game_over=True
                )

                await interaction.edit_original_response(
                    embed=embed,
                    attachments=files,
                    view=self
                )

                self.stop()

            except Exception as e:

                print(f"[BJ STAND ERROR] {e}")

                await self.send_error(
                    interaction,
                    "An error occurred."
                )

    # ======================================
    # ダブルダウン
    # ======================================

    @discord.ui.button(
        label="DOUBLE",
        style=discord.ButtonStyle.red
    )
    async def double_down(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.defer()

        async with self.lock:

            if self.game_over:

                await self.send_error(
                    interaction,
                    "This game has ended."
                )
                return

            # 使用済みなら拒否
            if self.doubled_down or not self.can_double_down:

                button.disabled = True

                await self.send_error(
                    interaction,
                    "Double is not available."
                )
                return

            try:

                # 追加で必要な金額
                additional_bet = self.original_bet

                current_score = get_score(self.user_id)

                # 残高確認
                if current_score < additional_bet:

                    await self.send_error(
                        interaction,
                        f"Insufficient balance.\n"
                        f"Additional amount required: {bj_money(additional_bet)}\n"
                        f"Current balance: {bj_money(current_score)}"
                    )
                    return

                # ==================================
                # 二重使用防止
                # ==================================

                self.doubled_down = True
                self.can_double_down = False

                # 即座にボタン無効化
                button.disabled = True

                # ヒット・スタンドも無効化
                self.hit.disabled = True
                self.stand.disabled = True

                # ==================================
                # 追加賭け金徴収
                # ==================================

                set_score(
                    self.user_id,
                    current_score - additional_bet
                )

                # 合計賭け金を2倍にする
                self.bet += additional_bet

                # ==================================
                # カードを1枚だけ引く
                # ==================================

                self.check_deck()

                self.player_hand.append(
                    self.deck.pop()
                )

                p_score = calculate_hand(
                    self.player_hand
                )

                # ==================================
                # 自動勝負
                # ==================================

                if p_score > 21:

                    self.finish_game(
                        "DOUBLE BUST — YOU LOSE 😭",
                        "lose"
                    )

                else:

                    self.resolve_dealer()

                # 終了ログ
                await self.send_bj_log()

                embed, files = self.create_embed_and_files(
                    game_over=True
                )

                await interaction.edit_original_response(
                    embed=embed,
                    attachments=files,
                    view=self
                )

                self.stop()

            except Exception as e:

                print(f"[BJ DOUBLE DOWN ERROR] {e}")

                await self.send_error(
                    interaction,
                    "ダブルダウンの処理中にエラーが発生しました。"
                )

    # ======================================
    # Embed・画像作成
    # ======================================

    def create_embed_and_files(self, game_over=False):

        color = (
            self.final_color
            if game_over and self.settled
            else discord.Color.gold()
        )

        embed = discord.Embed(
            title="🃏 BLACKJACK",
            color=color
        )

        p_score = calculate_hand(self.player_hand)
        d_score = calculate_hand(self.dealer_hand)

        # ----------------------------------
        # ディーラー・プレイヤーのカード表示
        # ----------------------------------

        if game_over:
            dealer_text = f"HAND (TOTAL: {d_score})"
            dealer_cards = list(self.dealer_hand)
        else:
            dealer_text = "HAND (2ND CARD HIDDEN)"
            dealer_cards = [self.dealer_hand[0]]

        if self.card_mode == "photo":
            dealer_paths = [
                get_card_image_path(card["suit"], card["val"])
                for card in dealer_cards
            ]
            if not game_over:
                dealer_paths.append(get_card_image_path("back", 0))
            player_paths = [
                get_card_image_path(card["suit"], card["val"])
                for card in self.player_hand
            ]
            table_path = create_bj_table_image(
                dealer_paths,
                player_paths,
                self.image_path,
            )
            if table_path:
                files = [discord.File(table_path, filename="bj_cards.png")]
                embed.set_image(url="attachment://bj_cards.png")
            else:
                files = []
            d_cards_str = "写真を確認してね。"
            p_cards_str = "写真を確認してね。"
        else:
            dealer_emojis = [
                get_card_emoji(card["suit"], card["val"])
                or f"{card['suit'].upper()} {card['val']}"
                for card in dealer_cards
            ]
            if not game_over:
                dealer_emojis.append(get_card_emoji("back", 0) or "HIDDEN")
            d_cards_str = " ".join(dealer_emojis)

            player_emojis = [
                get_card_emoji(card["suit"], card["val"])
                or f"{card['suit'].upper()} {card['val']}"
                for card in self.player_hand
            ]
            p_cards_str = " ".join(player_emojis)
            files = []

        # ----------------------------------
        # 手札表示（見た目のみ：カードを大きな見出しにする）
        # ----------------------------------

        embed.description = (
            f"**DEALER {dealer_text}**\n"
            f"# {d_cards_str}\n\n"
            f"**PLAYER HAND (TOTAL: {p_score})**\n"
            f"# {p_cards_str}"
        )

        # ----------------------------------
        # 賭け金表示
        # ----------------------------------

        embed.add_field(
            name="💰 BET",
            value=bj_money(self.bet),
            inline=True
        )

        if self.doubled_down:

            embed.add_field(
                name="EXTRA BET",
                value=bj_money(self.original_bet),
                inline=True
            )

        # ----------------------------------
        # 終了後
        # ----------------------------------

        if game_over:

            embed.add_field(
                name="RESULT",
                value=self.final_result,
                inline=False
            )

            embed.add_field(
                name="📊 PROFIT",
                value=f"**{bj_money_change(self.final_profit)}**",
                inline=True
            )

            embed.add_field(
                name="💵 RETURN",
                value=f"**{bj_money(self.final_returned)}**",
                inline=True
            )

            embed.set_footer(
                text="BLACKJACK • GAME OVER"
            )

        else:

            embed.add_field(
                name="🎮 ACTIONS",
                value=(
                    "HIT: Draw a card\n"
                    "STAND: Keep your hand\n"
                    "DOUBLE: Double your bet and draw one card"
                ),
                inline=False
            )

        return embed, files


# ==========================================
# ブラックジャック開始コマンド
# ==========================================

@bot.command(name="bj")
async def blackjack(ctx, bet: int = None):

    user_id = ctx.author.id

    # --------------------------------------
    # 賭け金確認
    # --------------------------------------

    if bet is None:
        await ctx.send("使い方：`.bj 1000`")
        return

    # サーバーの設定（最低・最高賭け金）を取得
    settings = get_server_settings(ctx.guild.id)
    bet_limits = settings.get("bet_limits", {})
    bj_limit = bet_limits.get("bj", {"min": 0, "max": "inf"})
    
    min_bet = bj_limit.get("min", 0)
    max_bet = bj_limit.get("max", "inf")

    if bet < min_bet:
        await ctx.send(f"ブラックジャックの最低賭け金は **{bj_money(min_bet)}** です。")
        return

    if max_bet != "inf" and bet > max_bet:
        max_str = bj_money(max_bet)
        await ctx.send(f"ブラックジャックの最高賭け金は **{max_str}** までです。")
        return

    # --------------------------------------
    # 同時ゲーム防止
    # --------------------------------------

    if user_id in active_blackjack_users:

        await ctx.send(
            "既にブラックジャックをプレイ中です！"
        )
        return

    # --------------------------------------
    # 残高確認
    # --------------------------------------

    score = get_score(user_id)

    if score < bet:

        await ctx.send(
            f"Insufficient balance.\n"
            f"必要額：{bj_money(bet)}\n"
            f"現在の残高：{bj_money(score)}"
        )
        return

    # --------------------------------------
    # ゲーム開始
    # --------------------------------------

    active_blackjack_users.add(user_id)

    try:

        set_score(
            user_id,
            score - bet
        )

        # ----------------------------------
        # 山札作成
        # ----------------------------------

        suits = [
            "spade",
            "club",
            "diamond",
            "heart"
        ]

        values = [
            "A", "2", "3", "4", "5",
            "6", "7", "8", "9", "10",
            "J", "Q", "K"
        ]

        deck = [
            {"suit": s, "val": v}
            for s in suits
            for v in values
        ]

        random.shuffle(deck)

        # ----------------------------------
        # 初期手札
        # ----------------------------------

        player_hand = [
            deck.pop(),
            deck.pop()
        ]

        dealer_hand = [
            deck.pop(),
            deck.pop()
        ]

        # ----------------------------------
        # View作成
        # ----------------------------------

        view = BlackjackView(
            ctx,
            deck,
            player_hand,
            dealer_hand,
            bet
        )

        # ----------------------------------
        # 初期BJ判定
        # ----------------------------------

        player_bj = is_blackjack(player_hand)
        dealer_bj = is_blackjack(dealer_hand)

        if player_bj and dealer_bj:

            view.finish_game(
                "BOTH BLACKJACK — PUSH 🤝",
                "push"
            )

        elif player_bj:

            view.finish_game(
                "NATURAL BLACKJACK — YOU WIN! 🎉",
                "bj"
            )

        elif dealer_bj:

            view.finish_game(
                "DEALER BLACKJACK — YOU LOSE",
                "lose"
            )

        # ----------------------------------
        # Embed作成
        # ----------------------------------

        embed, files = view.create_embed_and_files(
            game_over=view.game_over
        )

        if files:

            view.message = await ctx.send(
                embed=embed,
                files=files,
                view=view
            )

        else:

            view.message = await ctx.send(
                embed=embed,
                view=view
            )

        # 初期ブラックジャックなどで即終了した場合
        if view.game_over:
            await view.send_bj_log()
            view.stop()

    except Exception as e:

        print(f"[BJ START ERROR] {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()

        # 開始失敗時の返金
        if 'view' not in locals() or not view.settled:

            try:

                current_score = get_score(user_id)

                set_score(
                    user_id,
                    current_score + bet
                )

            except Exception as refund_error:

                print(f"[BJ REFUND ERROR] {refund_error}")

            active_blackjack_users.discard(user_id)

        await ctx.send(
            "ブラックジャックの開始に失敗しました。"
        )
        
from PIL import Image, ImageDraw
import os

from PIL import Image, ImageDraw
import os

from PIL import Image, ImageDraw
import os

import os
import random
import asyncio
import math
from datetime import datetime, timezone
import discord
from PIL import Image, ImageDraw

# ==================================================
# 🎡 ルーレットゲーム（ボール位置・半径調整完了版）
# ==================================================

# ジャックポットのプール管理用関数
def get_jackpot_pool():
    if "pool" not in jackpot_data:
        jackpot_data["pool"] = 10000
        save_json(JACKPOT_FILE, jackpot_data)
    return int(jackpot_data["pool"])

def add_jackpot_pool(amount):
    current = get_jackpot_pool()
    jackpot_data["pool"] = current + int(amount)
    save_json(JACKPOT_FILE, jackpot_data)
    return jackpot_data["pool"]

def reset_jackpot_pool(amount=10000):
    jackpot_data["pool"] = int(amount)
    save_json(JACKPOT_FILE, jackpot_data)


# 各ベット位置の正確な座標マップ（ベット確認用のテーブル画像サイズ: 1070 × 607 用）
ROULETTE_COORDINATES = {
    # 色（ダイヤの位置）
    "red": (469, 119),
    "black": (600, 119),
    
    # 奇数・偶数・ハイロー・ダースなど（外側エリアの座標）
    "even": (300, 119),
    "odd": (700, 119),
    "1 to 18": (180, 119),
    "19 to 36": (820, 119),
    "1 to 12": (300, 550),
    "13 to 24": (535, 550),
    "25 to 36": (770, 550),
    
    # 0の位置
    0: (108, 294),
}

# 1〜36 の数字座標を辞書に一気にマージ
ROULETTE_COORDINATES.update({
    1: (174, 383),  2: (174, 295),  3: (174, 206),
    4: (240, 383),  5: (240, 295),  6: (240, 206),
    7: (306, 383),  8: (306, 295),  9: (306, 206),
    10: (372, 383), 11: (372, 295), 12: (372, 206),
    13: (437, 383), 14: (437, 295), 15: (437, 206),
    16: (503, 383), 17: (503, 295), 18: (503, 206),
    19: (568, 383), 20: (568, 295), 21: (568, 206),
    22: (634, 383), 23: (634, 295), 24: (634, 206),
    25: (700, 383), 26: (700, 295), 27: (700, 206),
    28: (765, 383), 29: (765, 295), 30: (765, 206),
    31: (831, 383), 32: (831, 295), 33: (831, 206),
    34: (897, 383), 35: (897, 295), 36: (897, 206),
})

# ヨーロピアンルーレットのホイール上の数字の並び順（時計回り）
WHEEL_NUMBERS = [
    0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8, 23, 
    10, 5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12, 35, 3, 26
]


def generate_roulette_table_image(target_key):
    """
    【ベット確認用】指定されたテーブル上の位置にチップを置いて画像を生成する
    """
    board_path = "cards/IMG_0715.jpeg"
    chip_path = "cards/IMG_0730.jpeg"
    
    if not os.path.exists(board_path) or not os.path.exists(chip_path):
        return None
        
    base_image = Image.open(board_path).convert("RGBA")
    
    chip_img = Image.open(chip_path).convert("RGBA")
    chip_size = 40
    chip_img = chip_img.resize((chip_size, chip_size), Image.Resampling.LANCZOS)
    
    mask = Image.new("L", (chip_size, chip_size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, chip_size, chip_size), fill=255)
    
    rounded_chip = Image.new("RGBA", (chip_size, chip_size))
    rounded_chip.paste(chip_img, (0, 0), mask=mask)
    
    target_clean = str(target_key).strip().lower()
    
    if target_clean.isdigit():
        lookup_key = int(target_clean)
    else:
        lookup_key = target_clean
    
    if lookup_key in ROULETTE_COORDINATES:
        x, y = ROULETTE_COORDINATES[lookup_key]
        paste_x = x - chip_size // 2
        paste_y = y - chip_size // 2
        base_image.paste(rounded_chip, (paste_x, paste_y), mask=rounded_chip)
        
    output_path = "cards/current_roulette_board.png"
    os.makedirs("cards", exist_ok=True)
    base_image.save(output_path)
    
    return output_path


def remove_ball_background(ball_path, output_path="cards/transparent_ball.png"):
    """
    金色のボール画像（IMG_0751.jpeg）の白い背景を透明にして保存する
    """
    if not os.path.exists(ball_path):
        return None
        
    img = Image.open(ball_path).convert("RGBA")
    datas = img.getdata()
    
    new_data = []
    for item in datas:
        if item[0] > 220 and item[1] > 220 and item[2] > 220:
            new_data.append((255, 255, 255, 0))
        else:
            new_data.append(item)
            
    img.putdata(new_data)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    img.save(output_path, "PNG")
    return output_path


def generate_wheel_result_image(landed_number):
    """
    【結果発表用】円形ホイール（IMG_0734.jpeg）の白背景を透過し、赤黒数字の帯の上にボールを置く
    """
    wheel_path = "cards/IMG_0734.jpeg" 
    raw_ball_path = "cards/IMG_0751.jpeg"      
    
    ball_path = remove_ball_background(raw_ball_path, "cards/transparent_ball.png")
    
    if not os.path.exists(wheel_path) or not ball_path:
        return None

    base_image = Image.open(wheel_path).convert("RGBA")
    
    # ホイール側の白背景を透明化
    datas = base_image.getdata()
    new_data = []
    for item in datas:
        if item[0] > 220 and item[1] > 220 and item[2] > 220:
            new_data.append((255, 255, 255, 0))
        else:
            new_data.append(item)
    base_image.putdata(new_data)

    width, height = base_image.size
    center_x = width / 2
    center_y = height / 2
    
    # ▼【調整】赤黒数字の帯の位置に合うように半径を外側（0.42）に広げました
    radius = min(width, height) * 0.24  
    
    try:
        index = WHEEL_NUMBERS.index(int(landed_number))
    except ValueError:
        return None
        
    angle_deg = (index * (360 / len(WHEEL_NUMBERS))) - 90
    angle_rad = math.radians(angle_deg)
    
    ball_x = center_x + radius * math.cos(angle_rad)
    ball_y = center_y + radius * math.sin(angle_rad)
    
    ball_img = Image.open(ball_path).convert("RGBA")
    
    # ボールのサイズ（全体の約5.5%）
    ball_size = int(min(width, height) * 0.04)  
    ball_img = ball_img.resize((ball_size, ball_size), Image.Resampling.LANCZOS)
    
    paste_x = int(ball_x - ball_size / 2)
    paste_y = int(ball_y - ball_size / 2)
    base_image.paste(ball_img, (paste_x, paste_y), mask=ball_img)
    
    output_path = "cards/current_wheel_result.png"
    os.makedirs("cards", exist_ok=True)
    base_image.save(output_path)
    
    return output_path


ROULETTE_RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
ROULETTE_BLACK = {2, 4, 6, 8, 10, 11, 13, 15, 17, 20, 22, 24, 26, 28, 29, 31, 33, 35}


# 1. ベット確認用のボタン View
class RouletteConfirmView(discord.ui.View):
    def __init__(self, ctx, bet, target_clean, target_raw):
        super().__init__(timeout=60)
        self.ctx = ctx
        self.bet = bet
        self.target_clean = target_clean
        self.target_raw = target_raw
        self.confirmed = False
        self.message = None

    @discord.ui.button(label="確認（ルーレット開始）", style=discord.ButtonStyle.green, emoji="🎡")
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("他の人のゲームのボタンは押せないよ！", ephemeral=True)
            return

        if self.confirmed:
            return
        self.confirmed = True

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(content="🎡 ルーレットを回転中...", embed=None, view=self, attachments=[])
        await execute_roulette_game(self.ctx, interaction.message, self.bet, self.target_clean, self.target_raw)

    async def on_timeout(self):
        if not self.confirmed:
            for child in self.children:
                child.disabled = True
            if self.message:
                try:
                    await self.message.edit(content="⏰ 時間切れでキャンセルされたよ。", view=self, attachments=[])
                except:
                    pass


# 2. ルーレットのメイン処理（ボタン押下後）
async def execute_roulette_game(ctx, message, bet, target_clean, target_raw):
    current_score = get_score(ctx.author.id)
    if bet > current_score:
        await message.edit(content=f"残高が足りないよ！\n残高：**{money(current_score)}**", view=None)
        return

    set_score(ctx.author.id, current_score - bet)

    landed_number = random.randint(0, 36)
    if landed_number == 0:
        landed_color = "green"
        color_emoji = "🟢"
    elif landed_number in ROULETTE_RED:
        landed_color = "red"
        color_emoji = "🔴"
    else:
        landed_color = "black"
        color_emoji = "⚫"

    bet_type = None
    bet_value = None

    if target_clean.isdigit():
        num = int(target_clean)
        if 0 <= num <= 36:
            bet_type = "number"
            bet_value = num
    elif target_clean in ["red", "赤"]:
        bet_type = "color"
        bet_value = "red"
    elif target_clean in ["black", "黒"]:
        bet_type = "color"
        bet_value = "black"
    elif target_clean in ["odd", "奇数"]:
        bet_type = "even_odd"
        bet_value = "odd"
    elif target_clean in ["even", "偶数"]:
        bet_type = "even_odd"
        bet_value = "even"
    elif target_clean in ["1 to 18", "19 to 36"]:
        bet_type = "high_low"
        bet_value = target_clean
    elif target_clean in ["1 to 12", "13 to 24", "25 to 36"]:
        bet_type = "dozen"
        bet_value = target_clean

    won = False
    multiplier = 0

    if bet_type == "number" and bet_value == landed_number:
        won = True
        multiplier = 36
    elif bet_type == "color" and bet_value == landed_color:
        won = True
        multiplier = 2
    elif bet_type == "even_odd" and landed_number != 0:
        if bet_value == "odd" and landed_number % 2 != 0:
            won = True
            multiplier = 2
        elif bet_value == "even" and landed_number % 2 == 0:
            won = True
            multiplier = 2
    elif bet_type == "high_low" and landed_number != 0:
        if bet_value == "1 to 18" and 1 <= landed_number <= 18:
            won = True
            multiplier = 2
        elif bet_value == "19 to 36" and 19 <= landed_number <= 36:
            won = True
            multiplier = 2
    elif bet_type == "dozen" and landed_number != 0:
        if bet_value == "1 to 12" and 1 <= landed_number <= 12:
            won = True
            multiplier = 3
        elif bet_value == "13 to 24" and 13 <= landed_number <= 24:
            won = True
            multiplier = 3
        elif bet_value == "25 to 36" and 25 <= landed_number <= 36:
            won = True
            multiplier = 3

    payout = bet * multiplier if won else 0
    profit = payout - bet
    new_score = (current_score - bet) + payout
    set_score(ctx.author.id, new_score)

    transfer_to_house(
        player_id=ctx.author.id,
        profit=profit,
        guild_id=ctx.guild.id if ctx.guild else None,
        game="roulette",
    )

    # 🔄 回転中のGIF演出（IMG_0745.gif を使用）
    spinning_gif_path = "cards/IMG_0745.gif"
    if os.path.exists(spinning_gif_path):
        try:
            await message.edit(
                content=None,
                embed=discord.Embed(title="🎡 ルーレット回転中...").set_image(url="attachment://spin.gif"),
                attachments=[discord.File(spinning_gif_path, filename="spin.gif")]
            )
        except:
            pass
    
    # ⏱️ 1.5秒間回転させる
    await asyncio.sleep(1.5)

    # 🎯【結果発表】円形ホイールの赤黒数字帯の上にボールを置いた画像を生成
    board_image_path = generate_wheel_result_image(landed_number)
    files = []
    if board_image_path and os.path.exists(board_image_path):
        files.append(discord.File(board_image_path, filename="roulette_result.png"))

    color = discord.Color.green() if won else discord.Color.red()
    result_text = f"🎉 **当たり！ 配当: {money(payout)}**" if won else "💸 **ハズレ…**"

    embed = discord.Embed(
        title="🎰 ルーレット結果",
        description=(
            f"プレイヤー：{ctx.author.mention}\n"
            f"賭けた内容：`{target_raw}` ({money(bet)})\n\n"
            f"🎯 出目：**{color_emoji} {landed_number}**\n\n"
            f"{result_text}\n"
            f"収支：**{money_change(profit)}**\n"
            f"残高：**{money(new_score)}**"
        ),
        color=color,
    )
    
    if files:
        embed.set_image(url="attachment://roulette_result.png")

    await message.edit(content=None, embed=embed, attachments=files if files else [], view=None)

    record_coin({
        "type": "roulette",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": ctx.guild.id if ctx.guild else None,
        "user_id": ctx.author.id,
        "username": str(ctx.author),
        "bet": bet,
        "target": target_raw,
        "landed": f"{color_emoji}{landed_number}",
        "won": won,
        "payout": payout,
        "profit": profit,
        "balance": new_score,
    })

    if ctx.guild is not None:
        await send_coin_log(
            ctx.guild,
            discord.Embed(
                title="🎰 ルーレットログ",
                description=(                    f"ユーザー：{ctx.author.mention} (`{ctx.author.id}`)\n"
                    f"賭け金：**{money(bet)}** | 賭け先：`{target_raw}`\n"
                    f"結果：{color_emoji} **{landed_number}** ({'当たり' if won else 'ハズレ'})\n"
                    f"配当：**{money(payout)}** | 収支：**{money_change(profit)}**\n"
                    f"残高：**{money(new_score)}**"
                ),
                color=color,
            ),
        )
        if profit > 0:
            await send_win_log(ctx.guild, ctx.author, "ルーレット", profit, payout, bet, f"出目: {color_emoji} {landed_number}")


# 3. ルーレットコマンド本体（ベット確認画面 ＋ チップ配置画像表示）
@bot.command(name="roulette", aliases=["r", "ルーレット"])
async def roulette_command(ctx, bet_text: str = None, target: str = None):
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return

    if bet_text is None or target is None:
        await ctx.reply(
            "【ルーレットの使い方】\n"
            "`.r <賭け金> <賭ける対象>`\n\n"
            "**賭け方の種類:**\n"
            "・数字（0〜36）: 例 `.r 100 7` （配当 36倍）\n"
            "・色（red / black / 赤 / 黒）: 例 `.r 100 red` （配当 2倍）\n"
            "・奇数/偶数（odd / even / 奇数 / 偶数）: 例 `.r 100 even` （配当 2倍）",
            mention_author=False,
        )
        return

    bet = resolve_bet(ctx.author.id, bet_text)
    if bet is None or bet <= 0:
        await ctx.reply("賭け金は正の数字か `all` で指定してね。", mention_author=False)
        return

    settings = get_server_settings(ctx.guild.id)
    bet_limits = settings.get("bet_limits", {})
    roulette_limit = bet_limits.get("roulette", {"min": 0, "max": "inf"})
    
    min_bet = roulette_limit.get("min", 0)
    max_bet = roulette_limit.get("max", "inf")

    if bet < min_bet:
        await ctx.reply(f"ルーレットの最低賭け金は **{money(min_bet)}** だよ。", mention_author=False)
        return

    if max_bet != "inf" and bet > max_bet:
        max_str = money(max_bet)
        await ctx.reply(f"ルーレットの最高賭け金は **{max_str}** までだよ。", mention_author=False)
        return

    current_score = get_score(ctx.author.id)
    if bet > current_score:
        await ctx.reply(f"残高が足りないよ！\n残高：**{money(current_score)}**", mention_author=False)
        return

    target_clean = target.strip().lower()
    valid_target = False
    if target_clean.isdigit() and 0 <= int(target_clean) <= 36:
        valid_target = True
    elif target_clean in ["red", "black", "赤", "黒", "odd", "even", "奇数", "偶数", "1 to 18", "19 to 36", "1 to 12", "13 to 24", "25 to 36"]:
        valid_target = True

    if not valid_target:
        await ctx.reply("賭ける対象が正しくないよ。（数字: 0-36, 色: red/black, 奇偶: odd/even など）", mention_author=False)
        return
    # 🎡 自分が賭けた位置にチップが置かれたボード画像を生成
    board_image_path = generate_roulette_table_image(target_clean)
    files = []
    if board_image_path and os.path.exists(board_image_path):
        files.append(discord.File(board_image_path, filename="roulette_confirm.png"))

    embed = discord.Embed(
        title="🎡 ルーレット ベット確認",
        description=(
            f"プレイヤー：{ctx.author.mention}\n"
            f"賭け金：**{money(bet)}**\n"
            f"賭け先：`{target}`\n\n"
            "内容とチップの位置を確認して下のボタンを押してね！"
        ),
        color=discord.Color.blurple()
    )
    
    if files:
        embed.set_image(url="attachment://roulette_confirm.png")

    view = RouletteConfirmView(ctx, bet, target_clean, target)
    msg = await ctx.reply(embed=embed, files=files if files else [], view=view, mention_author=False)
    view.message = msg



# ==================================================
# /userinfo DiscordユーザーIDから公開プロフィールを確認（Botオーナー専用）
# ==================================================

@bot.tree.command(
    name="userinfo",
    description="DiscordユーザーIDからユーザー情報を確認する（Botオーナー専用）",
)
@app_commands.describe(user_id="調べたいDiscordユーザーID（数字のみ）")
async def userinfo_command(interaction: discord.Interaction, user_id: str):
    if not await require_owner(interaction):
        return

    raw_id = str(user_id).strip()
    if not re.fullmatch(r"\d{17,20}", raw_id):
        await interaction.response.send_message(
            "有効なDiscordユーザーID（17〜20桁の数字）を入力してね。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        user = await bot.fetch_user(int(raw_id))
    except discord.NotFound:
        await interaction.followup.send("そのIDのユーザーは見つからなかったよ。IDを確認してね。", ephemeral=True)
        return
    except discord.Forbidden:
        await interaction.followup.send("Discordからユーザー情報を取得する権限がありません。", ephemeral=True)
        return
    except discord.HTTPException:
        await interaction.followup.send("Discordへの問い合わせに失敗したよ。少し待ってから再試行してね。", ephemeral=True)
        return

    embed = discord.Embed(
        title="Discord ユーザー情報",
        color=discord.Color.blurple(),
        timestamp=user.created_at,
    )
    embed.add_field(name="ユーザー名", value=f"{user.name}", inline=True)
    embed.add_field(name="表示名", value=user.global_name or "未設定", inline=True)
    embed.add_field(name="ユーザーID", value=f"`{user.id}`", inline=False)
    embed.add_field(name="Botアカウント", value="はい" if user.bot else "いいえ", inline=True)
    embed.add_field(
        name="アカウント作成日時",
        value=discord.utils.format_dt(user.created_at, style="F"),
        inline=False,
    )

    shared_guilds = [
        guild.name for guild in bot.guilds
        if guild.get_member(user.id) is not None
    ]
    embed.add_field(
        name=f"Botとの共通サーバー（キャッシュ上 {len(shared_guilds)}件）",
        value="、".join(shared_guilds[:15]) if shared_guilds else "キャッシュ上では確認できません",
        inline=False,
    )
    if user.avatar:
        embed.set_thumbnail(url=user.display_avatar.url)

    await interaction.followup.send(embed=embed, ephemeral=True)


# ==================================================
# /servers Botの参加サーバー数（オーナー専用）
# ==================================================

@bot.tree.command(
    name="servers",
    description="Botが現在参加しているサーバー一覧を表示する",
)
async def servers_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    # 先に応答を確保し、サーバー情報取得中のタイムアウトや二重応答を防ぐ
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    guilds = sorted(bot.guilds, key=lambda guild: guild.name.casefold())
    embed = discord.Embed(
        title="🤖 Bot 参加サーバー一覧",
        description=f"現在 **{len(guilds):,} サーバー** に参加しています。",
        color=discord.Color.blurple(),
    )

    for index, guild in enumerate(guilds, start=1):
        owner_name = "取得できません"
        try:
            owner = guild.owner or await guild.fetch_member(guild.owner_id)
            owner_name = f"{owner}（ID: {guild.owner_id}）"
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            owner_name = f"ID: {guild.owner_id}"

        embed.add_field(
            name=f"{index}. {guild.name}",
            value=(
                f"**サーバーID:** `{guild.id}`\n"
                f"**メンバー数:** {guild.member_count if guild.member_count is not None else '不明'}\n"
                f"**オーナー:** {owner_name}"
            ),
            inline=False,
        )

    embed.set_footer(text="オーナー専用表示 • 実行時点の情報")
    await interaction.followup.send(embed=embed, ephemeral=True)


# ==================================================
# 所持金管理システム（必要に応じて既存のDBや別ファイルのものに変更してください）
# ==================================================
USER_SCORES = {}  # ユーザーID: 所持金 の辞書


def get_user_score(user_id: int) -> int:
  # 初期所持金は 1000 コインとする
  return USER_SCORES.get(user_id, 1000)


def update_user_score(user_id: int, amount: int):
  current = get_user_score(user_id)
  USER_SCORES[user_id] = current + amount


import asyncio
import os
import random
import discord
from discord.ext import commands

# ==================================================
# 共通の所持金管理（本来の残高と完全共有）
# ==================================================
# scores / get_score / set_score は上部の共通残高システムを使用する。
# ここでJSONを再読み込みすると、メモリ上の最新残高を古い内容で上書きする
# 原因になるため、再読み込みや関数の再定義はしない。

def update_user_score(user_id: int, amount: int):
  current = get_score(user_id)
  set_score(user_id, current + int(amount))


import asyncio
import os
import random
from discord import ui
import discord
from PIL import Image

# ==================================================
# ハイ＆ロー 設定
# ==================================================

HL_SUITS = ["spade", "club", "diamond", "heart"]
HL_RANKS = {
    1: "A",
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "10",
    11: "J",
    12: "Q",
    13: "K",
}


def hl_make_deck():
  deck = [
      {"suit": suit, "val": value} for suit in HL_SUITS for value in HL_RANKS
  ]
  deck.extend([
      {"suit": "joker", "val": "JOKER"},
      {"suit": "joker", "val": "JOKER"},
  ])
  random.shuffle(deck)
  return deck


def hl_card_label(card):
  if card["suit"] == "joker":
    return "🃏 JOKER"
  suit_symbols = {
      "spade": "♠",
      "club": "♣",
      "diamond": "♦",
      "heart": "♥",
  }
  return f"{suit_symbols[card['suit']]} {HL_RANKS[card['val']]}"


def hl_card_image_path(card):
  return get_card_image_path(card["suit"], card["val"])


def calculate_odds(deck: list, current_card: dict, high: bool) -> float:
  """残りデッキと現在のカードから、HIGH/LOWのオッズ（倍率）を確率に基づいて計算する"""
  if current_card["suit"] == "joker":
    return 2.0

  old_val = current_card["val"]
  total_remaining = len(deck)
  if total_remaining == 0:
    return 1.0

  count_target = 0
  for card in deck:
    if card["suit"] == "joker":
      continue
    if high and card["val"] > old_val:
      count_target += 1
    elif not high and card["val"] < old_val:
      count_target += 1

  if count_target == 0:
    return 0.0

  probability = count_target / total_remaining
  raw_odds = 1.0 / probability
  odds = round(raw_odds * 0.95, 2)

  return max(odds, 1.05)


class HighLowButton(ui.Button):

  def __init__(self, label, style, action_type, disabled=False):
    super().__init__(label=label, style=style, disabled=disabled)
    self.action_type = action_type

  async def callback(self, interaction: discord.Interaction):
    view: HighLowView = self.view
    if self.action_type == "high":
      await view.choose(interaction, True)
    elif self.action_type == "low":
      await view.choose(interaction, False)
    elif self.action_type == "same":
      await view.choose(interaction, None)
    elif self.action_type == "fin":
      await view.finish(
          interaction,
          f"ゲームを終了して精算したよ！連続正解：**{view.streak}回**",
          won=True,
      )


class HighLowView(discord.ui.LayoutView):

  def __init__(self, owner_id: int, deck: list, current: dict, bet: int, guild):
    super().__init__(timeout=180)
    self.owner_id = owner_id
    self.guild = guild
    game_settings = get_server_settings(guild.id if guild else None)
    self.card_mode = game_settings.get("hl_card_mode", "photo")
    self.deck = deck
    self.current = current
    self.last_comparison = None
    self.bet = bet
    self.current_prize = bet
    self.streak = 0
    self.finished = False
    self.end_status = None
    self.final_profit = 0
    self.image_path = f"cards/hl_{id(self)}.png"
    self.lock = asyncio.Lock()

    self.render_cards(show_back=True)
    self.rebuild_container()

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.owner_id:
      await interaction.response.send_message(
          "このハイ＆ローを開始した人だけ操作できます。",
          ephemeral=True,
      )
      return False
    if self.finished:
      await interaction.response.send_message(
          "This game has ended.",
          ephemeral=True,
      )
      return False
    return True

  def card_emoji_text(self, show_back=True):
    # 負けた場合は、直前のカードと引いたカードを比較表示する。
    if self.finished and self.end_status == "Lose" and self.last_comparison:
      previous_card, revealed_card = self.last_comparison
      previous_emoji = get_card_emoji(previous_card["suit"], previous_card["val"]) or hl_card_label(previous_card)
      revealed_emoji = get_card_emoji(revealed_card["suit"], revealed_card["val"]) or hl_card_label(revealed_card)
      arrow_emoji = "<:emoji_6:1573327039774195863>"
      return f"{previous_emoji}　{arrow_emoji}　{revealed_emoji}"

    current_emoji = get_card_emoji(self.current["suit"], self.current["val"])
    if not current_emoji:
      current_emoji = hl_card_label(self.current)
    if show_back:
      back_emoji = get_card_emoji("back", 0) or "🂠"
      arrow_emoji = "<:emoji_6:1573327039774195863>"
      return f"{current_emoji}　{arrow_emoji}　{back_emoji}"
    return current_emoji

  def render_cards(self, show_back=True):
    if self.card_mode == "emoji":
      return True
    paths = [hl_card_image_path(self.current)]
    if show_back:
      paths.append(get_card_image_path("back", 0))
    image = merge_horizontal(paths)
    if image is None:
      return False

    # カードを従来表示の約1/3に縮小し、背景は完全な透明にする。
    display_size = (
        max(1, image.width // 3),
        max(1, image.height // 3),
    )
    image = image.resize(display_size, Image.Resampling.LANCZOS)
    image.save(self.image_path, format="PNG")
    return True

  def rebuild_container(self, show_back=True):
    self.clear_items()

    high_odds = calculate_odds(self.deck, self.current, True)
    low_odds = calculate_odds(self.deck, self.current, False)

    if self.finished:
      title_text = f"### {self.end_status}"
      won_value = f"+MTC {self.final_profit:,}" if self.final_profit > 0 else "0 MTC"
      desc_text = (
          f"**Bet** : **{self.bet:,} MTC**\n"
          f"**Won** : **{won_value}**"
      )
      if self.end_status != "Cash out":
        desc_text += (
            f"\n\n**Odds**\n"
            f"HIGH : **{high_odds}x**\n"
            f"LOW : **{low_odds}x**\n"
            f"SAME : **10x**"
        )
    else:
      title_text = "### HIGH&LOW"
      desc_text = (
          f"**Combo** : **{self.streak}**\n"
          f"**Bet** : **{self.bet:,} MTC**\n"
          f"**Won** : **{int(self.current_prize):,} MTC**\n\n"
          f"**Odds**\n"
          f"HIGH : **{high_odds}x**\n"
          f"LOW : **{low_odds}x**\n"
          f"SAME : **10x**"
      )

    accent_color = None
    if self.finished:
      if self.end_status == "Lose":
        accent_color = discord.Color.red()
      elif self.end_status == "Cash out":
        accent_color = discord.Color.green()

    card_component = (
        ui.MediaGallery(
            discord.MediaGalleryItem(
                media=f"attachment://{os.path.basename(self.image_path)}"
            )
        )
        if self.card_mode == "photo"
        else ui.TextDisplay(f"# {self.card_emoji_text(show_back=show_back)}")
    )

    container = ui.Container(
        ui.TextDisplay(title_text),
        card_component,
        ui.TextDisplay(desc_text),
        ui.TextDisplay(f"-# {len(self.deck)} cards"),
        ui.ActionRow(
            HighLowButton(
                "HIGH",
                discord.ButtonStyle.success,
                "high",
                disabled=self.finished,
            ),
            HighLowButton(
                "LOW", discord.ButtonStyle.danger, "low", disabled=self.finished
            ),
            HighLowButton(
                "SAME", discord.ButtonStyle.primary, "same", disabled=self.finished
            ),
            HighLowButton(
                "FIN",
                discord.ButtonStyle.secondary,
                "fin",
                disabled=self.finished,
            ),
        ),
        accent_color=accent_color,
    )

    self.add_item(container)

  async def update_message(
      self, interaction, description, show_back=True, disable=False
  ):
    self.rebuild_container(show_back=show_back)
    if self.card_mode == "photo":
      file = discord.File(
          self.image_path, filename=os.path.basename(self.image_path)
      )
      attachments = [file]
    else:
      attachments = []

    await interaction.response.edit_message(
        view=self,
        attachments=attachments,
    )

  async def finish(self, interaction, message, won=False):
    if self.finished:
      return
    self.finished = True

    final_payout = int(self.current_prize) if won else 0
    self.end_status = "Cash out" if won else "Lose"
    self.final_profit = final_payout - self.bet if won else 0
    if final_payout > 0:
      update_user_score(self.owner_id, final_payout)

    final_score = get_score(self.owner_id)
    if self.guild is not None:
      record_coin({
          "type": "highlow_settlement",
          "guild_id": self.guild.id,
          "user_id": str(self.owner_id),
          "balance": final_score,
      })
    profit = final_payout - self.bet
    if won:
      message += f"\n\n💰 **+{final_payout:,} コイン** を獲得しました！（所持金: {final_score:,} コイン）"
    else:
      message += f"\n\n💸 賭け金 **{self.bet:,} コイン** を失いました…（所持金: {final_score:,} コイン）"

    if profit > 0 and self.guild is not None:
      winner = bot.get_user(self.owner_id)
      if winner is None:
        try:
          winner = await bot.fetch_user(self.owner_id)
        except Exception:
          winner = None
      if winner is not None:
        await send_win_log(self.guild, winner, "HIGH&LOW", profit, final_payout, self.bet)
    if self.guild is not None:
      await send_coin_log(
          self.guild,
          discord.Embed(
              title="🃏 HIGH&LOW 精算ログ",
              description=(
                  f"ユーザー：<@{self.owner_id}> (`{self.owner_id}`)\n"
                  f"賭け金：**{money(self.bet)}**\n"
                  f"配当：**{money(final_payout)}**\n"
                  f"収支：**{money_change(profit)}**\n"
                  f"残高：**{money(final_score)}**\n"
                  f"Combo：**{self.streak}**"
              ),
              color=discord.Color.green() if won else discord.Color.red(),
          ),
      )

    await self.update_message(
        interaction, message, show_back=False, disable=True
    )

  async def choose(self, interaction, high=None):
    async with self.lock:
      if self.finished:
        await interaction.response.send_message(
            "This game has ended.",
            ephemeral=True,
        )
        return

      if not self.deck:
        await self.finish(
            interaction,
            f"山札がなくなったよ！連続正解：**{self.streak}回**",
            won=True,
        )
        return

      odds = None if high is None else calculate_odds(self.deck, self.current, high)
      if high is not None and odds <= 0.0:
        await interaction.response.send_message(
            "その選択肢に該当するカードが残っていません！別のほうを選んでね。",
            ephemeral=True,
        )
        return

      # Web OWO通常モードと同じく、3連勝ごとに0.25x（最大2.00x）を加算。
      combo_bonus = min(2.00, (self.streak // 3) * 0.25)
      effective_odds = round(odds + combo_bonus, 2) if high is not None else None

      next_card = self.deck.pop()
      self.last_comparison = (self.current.copy(), next_card.copy())
      old_rank = self.current["val"]
      next_rank = next_card["val"]

      if self.current["suit"] == "joker" or next_card["suit"] == "joker":
        self.current = next_card
        self.render_cards(show_back=True)
        await self.update_message(
            interaction,
            f"🃏 ジョーカー！引き分けだよ。連続正解数と賞金はそのまま。\\n次のカードは HIGH？ LOW？",
        )
        return

      if high is None:
        self.current = next_card
        self.render_cards(show_back=False)
        if old_rank == next_rank:
          self.current_prize = self.bet * 10
          await self.finish(
              interaction,
              f"🎯 SAME成功！同じ数字だよ！**10倍払い出し**！",
              won=True,
          )
        else:
          await self.finish(
              interaction,
              f"❌ SAME失敗！次のカードは **{hl_card_label(next_card)}** でした。",
              won=False,
          )
        return

      self.current = next_card
      self.render_cards(show_back=True)

      # OWO通常モードでは同じ数字は当たりではなく、HIGH/LOWの不正解。
      if old_rank == next_rank:
        await self.finish(
            interaction,
            f"❌ 同じ数字！HIGH / LOW は不正解だよ。次のカードは **{hl_card_label(next_card)}** でした。\\n連続正解：**{self.streak}回**",
            won=False,
        )
        return

      correct = (next_rank > old_rank) if high else (next_rank < old_rank)
      if correct:
        earned_bonus = max(1, int(self.bet * (effective_odds - 1.0)))
        self.streak += 1
        self.current_prize += earned_bonus
        await self.update_message(
            interaction,
            f"✅ 正解！(+{earned_bonus:,}コイン / オッズ{effective_odds}倍 / COMBO +{combo_bonus:.2f}x) 次のカードは **{hl_card_label(next_card)}**！\\n次のカードは HIGH？ LOW？",
        )
      else:
        await self.finish(
            interaction,
            f"❌ 不正解！次のカードは **{hl_card_label(next_card)}** でした。\\n連続正解：**{self.streak}回**",
            won=False,
        )

  async def on_timeout(self):
    if not self.finished:
      self.finished = True
      final_score = get_score(self.owner_id)
      if self.guild is not None:
        record_coin({
            "type": "highlow_timeout",
            "guild_id": self.guild.id,
            "user_id": str(self.owner_id),
            "balance": final_score,
        })
        await send_coin_log(
            self.guild,
            discord.Embed(
                title="🃏 HIGH&LOW タイムアウトログ",
                description=(
                    f"ユーザー：<@{self.owner_id}> (`{self.owner_id}`)\n"
                    f"賭け金：**{money(self.bet)}**\n"
                    f"配当：**{money(0)}**\n"
                    f"収支：**{money_change(-self.bet)}**\n"
                    f"残高：**{money(final_score)}**\n"
                    f"Combo：**{self.streak}**"
                ),
                color=discord.Color.red(),
            ),
        )
    try:
      if os.path.exists(self.image_path):
        os.remove(self.image_path)
    except OSError:
      pass


# ==================================================
# ==================================================
# TREASURE HUNT
# ==================================================

TH_LANES = 9
TH_GREEN_DEPTH = 3
TH_BROWN_DEPTH = 6
TH_LANE_LABELS = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨"]
active_treasure_hunt_users = set()


class TreasureHuntView(discord.ui.View):
    def __init__(self, ctx, bet_amount, lane):
        super().__init__(timeout=600)
        self.ctx = ctx
        self.owner_id = ctx.author.id
        self.guild = ctx.guild
        self.bet = int(bet_amount)
        self.lock = asyncio.Lock()
        self.finished = False
        self.message = None
        self.selected_lane = int(lane) - 1
        self.total_digs = 0
        self.profit = 0
        self.found = []

        self.game_settings = get_server_settings(ctx.guild.id if ctx.guild else None)

        # 緑3段のどこか1マスに💰
        self.money_cell = (
            random.randrange(TH_LANES),
            random.randrange(TH_GREEN_DEPTH),
        )

        # 設定した確率で各レーンにダイヤを配置
        diamond_chance = self.game_settings.get("th_diamond_chance", 70)
        self.diamonds = {
            lane: (random.randrange(TH_BROWN_DEPTH) if random.random() * 100 < diamond_chance else None)
            for lane in range(TH_LANES)
        }

        # 設定した確率で宝箱を配置
        # 配置する場合、80%の確率でダイヤと同じレーンの「ダイヤより下」に置く
        self.chest = None
        if random.random() * 100 < self.game_settings.get("th_chest_chance", 25):
            below_diamond_positions = [
                (lane, depth)
                for lane in range(TH_LANES)
                for depth in range(TH_BROWN_DEPTH)
                if self.diamonds[lane] is not None
                and depth > self.diamonds[lane]
            ]

            all_possible_positions = [
                (lane, depth)
                for lane in range(TH_LANES)
                for depth in range(TH_BROWN_DEPTH)
                if self.diamonds[lane] != depth
            ]

            if below_diamond_positions and random.random() < 0.80:
                self.chest = random.choice(below_diamond_positions)
            else:
                self.chest = random.choice(all_possible_positions)

        # 各レーンは設定した確率で、茶色6段のどこかに岩を1個配置
        self.rocks = set()
        rock_chance = self.game_settings.get("th_rock_chance", 50)
        for lane in range(TH_LANES):
            if random.random() * 100 < rock_chance:
                possible = [
                    depth for depth in range(TH_BROWN_DEPTH)
                    if self.diamonds[lane] != depth
                    and self.chest != (lane, depth)
                ]
                if possible:
                    self.rocks.add((lane, random.choice(possible)))

        # 選んだレーンの掘削位置。0〜2=緑、3〜8=茶色
        self.depths = [0] * TH_LANES
        self.revealed = [
            [None for _ in range(TH_GREEN_DEPTH + TH_BROWN_DEPTH)]
            for _ in range(TH_LANES)
        ]

        self.add_item(TreasureHuntDigButton())
        self.add_item(TreasureHuntAllDigButton())
        self.add_item(TreasureHuntFinButton())

    def render_map(self, reveal_all=False):
        # Discord上で数字と9列をそろえるため、等幅コードブロックで表示
        lines = [" ".join(TH_LANE_LABELS)]
        for depth in range(TH_GREEN_DEPTH + TH_BROWN_DEPTH):
            row = []
            for lane in range(TH_LANES):
                cell = self.revealed[lane][depth]
                if reveal_all and depth < TH_GREEN_DEPTH:
                    if self.money_cell == (lane, depth):
                        cell = "💰"
                    elif cell is None:
                        cell = "🟩"
                elif reveal_all and depth >= TH_GREEN_DEPTH:
                    brown_depth = depth - TH_GREEN_DEPTH
                    if self.diamonds[lane] == brown_depth:
                        cell = "💎"
                    elif self.chest == (lane, brown_depth):
                        cell = "🪎"
                    elif (lane, brown_depth) in self.rocks:
                        cell = "🪨"
                    elif cell is None:
                        cell = "🟫"
                elif cell is None:
                    cell = "🟩" if depth < TH_GREEN_DEPTH else "🟫"
                row.append(cell)
            lines.append("".join(row))
        return chr(96) * 3 + "\n" + "\n".join(lines) + "\n" + chr(96) * 3

    def make_embed(self, status=None, reveal_all=False):
        embed = discord.Embed(
            title="⛏️ TREASURE HUNT",
            description=self.render_map(reveal_all=reveal_all),
            color=discord.Color.gold() if self.finished else discord.Color.green(),
        )
        lane_text = TH_LANE_LABELS[self.selected_lane] if self.selected_lane is not None else "-"
        result_text = status or ("\n".join(self.found[-3:]) if self.found else "-")
        embed.add_field(
            name="STATUS",
            value=(
                f"Bet : {money(self.bet)}\n"
                f"Digs : {self.total_digs}\n"
                f"Won : {money_change(self.profit)}\n"
                f"Balance : {money(get_score(self.owner_id))}\n"
                f"LANE : {lane_text}\n"
                f"Result : {result_text}"
            ),
            inline=False,
        )
        return embed

    async def select_lane(self, interaction, lane):
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("This game has ended.", ephemeral=True)
                return
            if self.selected_lane is not None and self.selected_lane != lane:
                await interaction.response.send_message(
                    f"レーン{TH_LANE_LABELS[self.selected_lane]}を選択済みだよ。他のレーンには変更できないよ。",
                    ephemeral=True,
                )
                return
            self.selected_lane = lane
            # レーン選択後は①〜⑨の選択ボタンを表示から取り除く
            for item in list(self.children):
                if isinstance(item, TreasureHuntLaneButton):
                    self.remove_item(item)
            await interaction.response.edit_message(
                embed=self.make_embed(f"レーン {TH_LANE_LABELS[lane]} を選択したよ。DIGで掘ってね。"),
                view=self,
            )

    async def dig_selected(self, interaction):
        await self.dig_lane(interaction, max_cells=1)

    async def dig_all_selected(self, interaction):
        await self.dig_lane(interaction, max_cells=None)

    async def dig_lane(self, interaction, max_cells=1):
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("This game has ended.", ephemeral=True)
                return

            lane = self.selected_lane
            total_depth = TH_GREEN_DEPTH + TH_BROWN_DEPTH
            start_depth = self.depths[lane]
            if start_depth >= total_depth:
                await interaction.response.send_message("このレーンは一番下まで掘り終わっているよ。", ephemeral=True)
                return

            end_depth = total_depth if max_cells is None else min(total_depth, start_depth + max_cells)
            # ALL DIGは残りマスをまとめて掘る。必要額を先に確認し、不足時は何も掘らない。
            total_cost = 0
            for depth in range(start_depth, end_depth):
                brown_depth = depth - TH_GREEN_DEPTH
                is_rock = depth >= TH_GREEN_DEPTH and (lane, brown_depth) in self.rocks
                total_cost += self.bet * (2 if is_rock else 1)

            score = get_score(self.owner_id)
            if score < total_cost:
                await interaction.response.send_message(
                    f"残高が足りないよ。必要額：**{money(total_cost)}** / 残高：**{money(score)}**",
                    ephemeral=True,
                )
                return

            # ALL DIGは処理に時間がかかるため、先に応答を確定してUnknown interactionを防ぐ
            await interaction.response.defer()

            results = []
            for depth in range(start_depth, end_depth):
                brown_depth = depth - TH_GREEN_DEPTH
                is_rock = depth >= TH_GREEN_DEPTH and (lane, brown_depth) in self.rocks
                dig_cost = self.bet * 2 if is_rock else self.bet

                set_score(self.owner_id, get_score(self.owner_id) - dig_cost)
                self.profit -= dig_cost
                self.total_digs += 1

                result = None
                if depth < TH_GREEN_DEPTH:
                    if self.money_cell == (lane, depth):
                        multiplier = random.randint(self.game_settings.get("th_green_min_multiplier", 9), self.game_settings.get("th_green_max_multiplier", 15))
                        payout = self.bet * multiplier
                        set_score(self.owner_id, get_score(self.owner_id) + payout)
                        self.profit += payout
                        result = f"💰 Green Money **{multiplier}x** / **+{money(payout)}**"
                        self.found.append(result)
                        self.revealed[lane][depth] = "💰"
                    else:
                        self.revealed[lane][depth] = "⬛"
                else:
                    if is_rock:
                        self.revealed[lane][depth] = "🪨"
                        result = f"🪨 ROCK / Dig cost **{money(dig_cost)} (2x)**"
                    elif self.diamonds[lane] == brown_depth:
                        diamond_type = random.choices(
                            ["Small Dia", "Medium Dia", "BIG Dia"],
                            weights=[75, 24, 1],
                            k=1,
                        )[0]
                        multiplier = self.game_settings.get("th_diamond_payouts", {"small": 5, "medium": 15, "big": 75}).get(
                            {"Small Dia": "small", "Medium Dia": "medium", "BIG Dia": "big"}[diamond_type], 5
                        )
                        payout = self.bet * multiplier
                        set_score(self.owner_id, get_score(self.owner_id) + payout)
                        self.profit += payout
                        result = f"💎 **{diamond_type}** / **{multiplier}x** / **+{money(payout)}**"
                        self.found.append(result)
                        self.revealed[lane][depth] = "💎"
                    elif self.chest == (lane, brown_depth):
                        chest_multiplier = self.game_settings.get("th_chest_payout", 150)
                        payout = self.bet * chest_multiplier
                        set_score(self.owner_id, get_score(self.owner_id) + payout)
                        self.profit += payout
                        result = f"🪎 **TREASURE CHEST** / **{chest_multiplier}x** / **+{money(payout)}**"
                        self.found.append(result)
                        self.revealed[lane][depth] = "🪎"
                    else:
                        self.revealed[lane][depth] = "⬛"

                self.depths[lane] = depth + 1
                if result:
                    results.append(result)

                current_score = get_score(self.owner_id)
                record_coin({
                    "type": "treasure_hunt_dig",
                    "timestamp": datetime.now(timezone.utc).timestamp(),
                    "guild_id": self.guild.id if self.guild else None,
                    "user_id": str(self.owner_id),
                    "username": str(self.ctx.author),
                    "bet": self.bet,
                    "dig_cost": dig_cost,
                    "lane": lane + 1,
                    "depth": depth + 1,
                    "balance": current_score,
                    "profit": self.profit,
                })

            if self.depths[lane] >= total_depth:
                self.finished = True
                active_treasure_hunt_users.discard(self.owner_id)
                for item in self.children:
                    item.disabled = True
                results.append("このレーンを最後まで掘ったよ。")
                await interaction.edit_original_response(
                    embed=self.make_embed("\n".join(results) or "ALL DIG 完了。", reveal_all=True),
                    view=self,
                )
                await self.send_final_log("レーン完掘")
                return

            if max_cells is None:
                status = f"ALL DIG — {end_depth - start_depth}マス掘ったよ。"
            else:
                status = f"レーン {TH_LANE_LABELS[lane]} を1マス掘ったよ。"
            if results:
                status += "\n" + "\n".join(results)
            await interaction.edit_original_response(embed=self.make_embed(status), view=self)

    async def finish_game(self, interaction):
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("This game has ended.", ephemeral=True)
                return
            self.finished = True
            active_treasure_hunt_users.discard(self.owner_id)
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(
                embed=self.make_embed("FIN — ゲーム終了。本来の宝の位置を公開したよ。", reveal_all=True),
                view=self,
            )
            await self.send_final_log("FIN")

    async def send_final_log(self, reason):
        if self.guild is None:
            return
        try:
            await send_coin_log(
                self.guild,
                discord.Embed(
                    title="⛏️ TREASURE HUNT LOG",
                    description=(
                        f"ユーザー：{self.ctx.author.mention} (`{self.owner_id}`)\n"
                        f"BET / DIG：**{money(self.bet)}**\n"
                        f"Digs：**{self.total_digs}**\n"
                        f"Won：**{money_change(self.profit)}**\n"
                        f"残高：**{money(get_score(self.owner_id))}**\n"
                        f"終了理由：{reason}"
                    ),
                    color=discord.Color.green() if self.profit >= 0 else discord.Color.red(),
                ),
            )
            if self.profit > 0:
                await send_win_log(
                    self.guild,
                    self.ctx.author,
                    "TREASURE HUNT",
                    self.profit,
                    self.profit + self.bet,
                    self.bet,
                    f"Digs: {self.total_digs} / {reason}",
                )
        except Exception:
            print("[TREASURE HUNT LOG ERROR]")
            traceback.print_exc()

    async def on_timeout(self):
        if self.finished:
            return
        self.finished = True
        active_treasure_hunt_users.discard(self.owner_id)
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    embed=self.make_embed("TIMEOUT — ゲーム終了。宝の位置を公開したよ。", reveal_all=True),
                    view=self,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        await self.send_final_log("タイムアウト")


class TreasureHuntLaneButton(discord.ui.Button):
    def __init__(self, lane):
        super().__init__(
            label=TH_LANE_LABELS[lane],
            style=discord.ButtonStyle.success,
            row=lane // 5,
        )
        self.lane = lane

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await view.select_lane(interaction, self.lane)


class TreasureHuntDigButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="DIG", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await self.view.dig_selected(interaction)


class TreasureHuntAllDigButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="ALL DIG", style=discord.ButtonStyle.success, row=2)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await self.view.dig_all_selected(interaction)


class TreasureHuntFinButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="FIN", style=discord.ButtonStyle.danger, row=2)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await self.view.finish_game(interaction)


@bot.command(name="th")
async def treasure_hunt_command(ctx: commands.Context, bet: str, lane: str):
    """宝探しゲームを開始（例：.th 100 1）"""
    if ctx.guild is None:
        await ctx.send("サーバー内で使ってね。")
        return
    try:
        bet_amount = int(str(bet).replace(",", "").strip())
        lane_number = int(str(lane).strip())
    except (TypeError, ValueError):
        await ctx.send("使い方：`.th 賭け金 1〜9`（例：`.th 100 3`）")
        return
    if bet_amount <= 0:
        await ctx.send("賭け金は1以上を指定してください。")
        return
    if lane_number < 1 or lane_number > TH_LANES:
        await ctx.send("レーンは1〜9から選んでね。")
        return
    if ctx.author.id in active_treasure_hunt_users:
        await ctx.send("すでにTREASURE HUNTをプレイ中だよ。")
        return

    # レーンはコマンドで指定。開始時には残高を引かず、DIG時に徴収する。
    view = TreasureHuntView(ctx, bet_amount, lane_number)
    active_treasure_hunt_users.add(ctx.author.id)
    try:
        view.message = await ctx.send(
            embed=view.make_embed(f"レーン {TH_LANE_LABELS[lane_number - 1]} を選択。DIGで掘ってね。"),
            view=view,
        )
    except Exception:
        active_treasure_hunt_users.discard(ctx.author.id)
        raise


@bot.group(name="o", invoke_without_command=True)
async def owo_helper(ctx: commands.Context):
    await ctx.send("使い方: o hl — OwOの進行中HighLowを分析するよ。")


@owo_helper.command(name="hl")
async def owo_highlow_advice(ctx: commands.Context):
    """同じチャンネルの最新OwO HighLowカードを確率分析する。"""
    state = latest_owo_hl_cards.get(ctx.channel.id)
    if not state:
        await ctx.send("OwOのHighLowカードをまだ検出できていないよ。ゲーム画面を表示してから o hl を実行してね。")
        return
    rank = state["rank"]
    higher = (14 - rank) * 4
    lower = (rank - 2) * 4
    same = 3
    probabilities = {"HIGHER": higher / 51, "LOWER": lower / 51, "SAME": same / 51}
    best = max(probabilities, key=probabilities.get)
    lines = [f"{name}: {prob * 100:.1f}%" for name, prob in probabilities.items()]
    await ctx.send(
        f"OwO HighLow 分析\n現在のカード: {state['text']} ({rank})\n"
        f"推定で最も出やすい選択: {best}\n" + "\n".join(lines) +
        "\n※標準52枚デッキを仮定した概算。OwO側の仕様や既出カードは未反映。"
    )


@bot.command(name="hl", aliases=["highlow"])
async def highlow_command(ctx: commands.Context, bet: str = "100"):
    """ハイ＆ローを開始（例: .hl 500, .hl all）"""
    score = get_score(ctx.author.id)

    # 「all」が指定された場合の判定
    if bet.lower() == "all":
        if score <= 250000:
            bet_amount = score
        else:
            bet_amount = 250000
    else:
        try:
            bet_amount = int(bet)
        except ValueError:
            await ctx.send(
                "賭け金には数値を指定するか、`all` を指定してください。",
                ephemeral=True,
            )
            return

    settings = get_server_settings(ctx.guild.id if ctx.guild else None)
    hl_limit = settings.get("bet_limits", {}).get("hl", {"min": 0, "max": "inf"})
    min_bet = int(hl_limit.get("min", 0))
    max_bet = hl_limit.get("max", "inf")

    if bet_amount <= 0:
        await ctx.send("賭け金は1以上の数値を指定してください。", ephemeral=True)
        return
    if bet_amount < min_bet:
        await ctx.send(f"ハイ＆ローの最低賭け金は **{money(min_bet)}** だよ。")
        return
    if max_bet != "inf" and bet_amount > int(max_bet):
        await ctx.send(f"ハイ＆ローの最高賭け金は **{money(max_bet)}** までだよ。")
        return

    if score < bet_amount:
        await ctx.send(
            f"所持金が足りません！ 現在の所持金: **{score:,} コイン**",
            ephemeral=True,
        )
        return

    # 本来の残高から賭け金を差し引く
    update_user_score(ctx.author.id, -bet_amount)
    score_after_bet = get_score(ctx.author.id)

    if ctx.guild is not None:
        record_coin({
            "type": "highlow_bet",
            "guild_id": ctx.guild.id,
            "user_id": str(ctx.author.id),
            "balance": score_after_bet,
        })
        await send_coin_log(
            ctx.guild,
            discord.Embed(
                title="🃏 HIGH&LOW ベットログ",
                description=(
                    f"ユーザー：{ctx.author.mention} (`{ctx.author.id}`)\n"
                    f"賭け金：**{money(bet_amount)}**\n"
                    f"ベット後残高：**{money(score_after_bet)}**"
                ),
                color=discord.Color.orange(),
            ),
        )

    deck = hl_make_deck()
    current = deck.pop()
    view = HighLowView(ctx.author.id, deck, current, bet_amount, ctx.guild)

    # HighLowView は LayoutView（Components V2）なので、通常の Embed は渡さず
    # View 内の Container とカード画像ファイルをそのまま送信する。
    try:
        if view.card_mode == "photo":
            if not os.path.exists(view.image_path):
                raise FileNotFoundError(f"HIGH&LOW card image not found: {view.image_path}")
            await ctx.send(
                file=discord.File(view.image_path, filename=os.path.basename(view.image_path)),
                view=view,
            )
        else:
            await ctx.send(view=view)
    except Exception:
        # 開始画面の送信に失敗した場合は、先に徴収したベットを返金する。
        update_user_score(ctx.author.id, bet_amount)
        raise

# ==================================================
# 景品配布機能
# ==================================================
from giveaway_feature import setup_giveaway
from race_feature import setup_race

setup_giveaway(bot, get_score, set_score, send_coin_log, OWNER_USER_ID)
setup_race(bot, get_score, set_score, money)


# ==================================================
# 大量メンション対策設定コマンド
# ==================================================

# スラッシュコマンド共通制限
# ==================================================

async def server_owner_slash_check(interaction: discord.Interaction):
    # MINATANNから移行した便利機能は、サーバーオーナーまたは管理者が利用可能
    command = interaction.command
    if command is not None:
        callback_module = getattr(command.callback, "__module__", "")
        if callback_module in {"minatann_features", "video_feature"}:
            return (
                interaction.guild is not None
                and (
                    interaction.user.id == interaction.guild.owner_id
                    or interaction.user.guild_permissions.administrator
                )
            )

        # 既存のBot所有者専用コマンドは、従来の require_owner 判定に任せる
        try:
            callback_source = inspect.getsource(command.callback)
        except (OSError, TypeError):
            callback_source = ""

        if "require_owner(" in callback_source:
            return True

    # サーバー内の通常スラッシュコマンドは、そのサーバーのオーナーのみ
    if interaction.guild is None:
        await interaction.response.send_message(
            "このコマンドはサーバー内のオーナーだけが使えます。",
            ephemeral=True,
        )
        return False

    if interaction.user.id != interaction.guild.owner_id:
        message = "❌ このスラッシュコマンドを使えるのは、このサーバーのオーナーだけです。"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False

    return True


# CommandTreeの共通チェックとして登録
bot.tree.interaction_check = server_owner_slash_check

# MINATANNの便利機能をMbotへ統合（元のMINATANNリポジトリは変更しない）
from minatann_features import register_minatann_features
register_minatann_features(bot)



# ==================================================
# 起動
# ==================================================

if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("環境変数 DISCORD_TOKEN が設定されていません。")

    Thread(target=run_web, daemon=True).start()
    bot.run(TOKEN)")
                    cursor.execute(
                        "SELECT language, theme, currency FROM web_user_preferences WHERE user_id = ?",
                        (uid,),
                    )
                    pref_row = cursor.fetchone()
                    if pref_row:
                        response["language"] = pref_row[0] if pref_row[0] in ("ja", "en") else "en"
                        response["theme"] = pref_row[1] if pref_row[1] in ("dark", "light") else "dark"
                        response["currency"] = pref_row[2] if pref_row[2] in ("$", "OWO") else "$"
                    else:
                        response.update({"language": "en", "theme": "dark", "currency": "$"})
                except Exception:
                    app.logger.exception("Could not read web preferences")
                    response.update({"language": "en", "theme": "dark", "currency": "$"})
    except Exception:
        app.logger.exception("Could not read shared balance")
        response["error"] = "balance_unavailable"
        return jsonify(response), 200

    return jsonify(response), 200


def web_poker_cards():
    ranks = '23456789TJQKA'
    suits = ['♠', '♥', '♦', '♣']
    deck = [r + suit for suit in suits for r in ranks]
    random.shuffle(deck)
    return deck

def web_poker_rank(cards):
    values = {'2':2,'3':3,'4':4,'5':5,'6':6,'7':7,'8':8,'9':9,'T':10,'J':11,'Q':12,'K':13,'A':14}
    best = (0,)
    for hand in itertools.combinations(cards, 5):
        nums = sorted([values[c[0]] for c in hand], reverse=True)
        counts = {n: nums.count(n) for n in set(nums)}
        groups = sorted(((cnt,n) for n,cnt in counts.items()), reverse=True)
        flush = len({c[1] for c in hand}) == 1
        uniq = sorted(set(nums), reverse=True)
        straight = 0
        if len(uniq) == 5 and uniq[0] - uniq[-1] == 4: straight = uniq[0]
        elif uniq == [14,5,4,3,2]: straight = 5
        if flush and straight: score = (8, straight)
        elif groups[0][0] == 4: score = (7, groups[0][1], groups[1][1])
        elif groups[0][0] == 3 and groups[1][0] == 2: score = (6, groups[0][1], groups[1][1])
        elif flush: score = (5, *nums)
        elif straight: score = (4, straight)
        elif groups[0][0] == 3: score = (3, groups[0][1], *sorted([n for n in nums if n != groups[0][1]], reverse=True))
        elif groups[0][0] == 2 and groups[1][0] == 2: score = (2, max(groups[0][1],groups[1][1]), min(groups[0][1],groups[1][1]), groups[2][1])
        elif groups[0][0] == 2: score = (1, groups[0][1], *sorted([n for n in nums if n != groups[0][1]], reverse=True))
        else: score = (0, *nums)
        if score > best: best = score
    return best

POKER_HAND_NAMES = ['ハイカード','ワンペア','ツーペア','スリーカード','ストレート','フラッシュ','フルハウス','フォーカード','ストレートフラッシュ']

def web_poker_state(cursor, uid):
    cursor.execute('SELECT state FROM web_poker_games WHERE user_id = ?', (uid,))
    row = cursor.fetchone()
    if not row: return None
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])

def web_poker_save(cursor, uid, state):
    cursor.execute('INSERT INTO web_poker_games (user_id, state, updated_at) VALUES (?, ?, CURRENT_TIMESTAMP) ON CONFLICT (user_id) DO UPDATE SET state = EXCLUDED.state, updated_at = CURRENT_TIMESTAMP', (uid, json.dumps(state, ensure_ascii=False)))

def web_poker_public(state):
    return {'ok':True,'phase':state['phase'],'stage':state['stage'],'pot':state['pot'],'community':state['community'],'hand':state['players'][0]['cards'],'players':[{'name':p['name'],'stack':p['stack'],'cards':p['cards'] if p.get('reveal') else ['🂠','🂠'],'folded':p['folded'],'is_user':i==0} for i,p in enumerate(state['players'])],'to_call':max(0,state['current_bet']-state['players'][0]['round_bet']),'message':state.get('message',''),'result':state.get('result'),'balance':state.get('balance')}

def web_poker_advance(state):
    players=state['players']; user=players[0]
    if user['folded']:
        winner=random.choice([p for p in players[1:] if not p['folded']])
        winner['stack'] += state['pot']; state['message']=winner['name']+' wins the pot.'; state['phase']='finished'; state['result']={'winner':winner['name'],'hand':'フォールド勝ち','payout':state['pot']}; return
    live=[p for p in players if not p['folded']]
    for npc in live[1:]:
        if npc['stack'] <= 0: continue
        strength=web_poker_rank(npc['cards']+state['community']) if len(state['community'])>=3 else random.random()
        if random.random()<0.12 and state['current_bet']>npc['round_bet']:
            npc['folded']=True
        else:
            due=max(0,state['current_bet']-npc['round_bet']); pay=min(due,npc['stack']); npc['stack']-=pay; npc['round_bet']+=pay; state['pot']+=pay
    if len([p for p in players if not p['folded']])==1:
        winner=next(p for p in players if not p['folded']); winner['stack'] += state['pot']; winner['reveal']=True
        state['phase']='finished'; state['result']={'winner':winner['name'],'hand':'フォールド勝ち','payout':state['pot']}; state['message']=winner['name']+' の勝ち'; return
    if state['stage']=='preflop': state['community'] += state['deck'][:3]; del state['deck'][:3]; state['stage']='flop'
    elif state['stage']=='flop': state['community'].append(state['deck'].pop(0)); state['stage']='turn'
    elif state['stage']=='turn': state['community'].append(state['deck'].pop(0)); state['stage']='river'
    else:
        contenders=[(web_poker_rank(p['cards']+state['community']),p) for p in players if not p['folded']]
        best=max(x[0] for x in contenders); winners=[p for score,p in contenders if score==best]; share=state['pot']//len(winners)
        for score,p in contenders: p['reveal']=True
        for p in winners: p['stack']+=share
        state['phase']='finished'; state['result']={'winner':', '.join(p['name'] for p in winners),'hand':POKER_HAND_NAMES[best[0]],'payout':share*len(winners)}; state['message']='ショーダウン！ '+state['result']['winner']+' の勝ち'; return
    state['current_bet']=0
    for p in players: p['round_bet']=0
    state['message']={'flop':'フロップ','turn':'ターン','river':'リバー'}[state['stage']]+' に進んだよ'

@app.route('/api/poker/start', methods=['POST'])
def web_api_poker_start():
    user=session.get('user')
    if not isinstance(user,dict) or not user.get('id'): return jsonify({'error':'login_required'}),401
    csrf=session.get('web_csrf_token'); supplied=request.headers.get('X-CSRF-Token','')
    if not csrf or not supplied or not secrets.compare_digest(csrf,supplied): return jsonify({'error':'csrf_failed'}),403
    data=request.get_json(silent=True) or {}; buyin=data.get('buyin')
    if not isinstance(buyin,int) or buyin not in (10,50,100,500): return jsonify({'error':'invalid_buyin','message':'チップ額を選んでね'}),400
    uid=str(user['id'])
    try:
        score=get_score(uid)
        if score < buyin: return jsonify({'error':'insufficient_score','message':'スコアが足りないよ','balance':score}),400
        deck=web_poker_cards(); players=[{'name':user.get('display_name') or 'YOU','cards':[deck.pop(),deck.pop()],'stack':buyin,'round_bet':0,'folded':False,'reveal':True}]
        for n in range(1,6): players.append({'name':'NPC '+str(n),'cards':[deck.pop(),deck.pop()],'stack':buyin,'round_bet':0,'folded':False,'reveal':False})
        state={'phase':'playing','stage':'preflop','deck':deck,'community':[],'players':players,'pot':0,'current_bet':0,'message':'ゲーム開始！アクションを選んでね','result':None,'balance':score-buyin,'buyin':buyin}
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE IF NOT EXISTS web_poker_games (user_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key = ?",(uid,str(SCORES_FILE)))
                row=cursor.fetchone(); current=int(row[0]) if row and row[0] is not None else 0
                if current<buyin: return jsonify({'error':'insufficient_score','message':'スコアが足りないよ','balance':current}),400
                cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",(uid,current-buyin,str(SCORES_FILE)))
                web_poker_save(cursor,uid,state)
        record_coin({
            "type": "web_poker_start", "user_id": uid, "stake": buyin,
            "before": score, "after": score - buyin, "net_change": -buyin,
            "source": "web",
        })
        schedule_web_coin_log(
            user, "ポーカー", "ゲーム開始・参加費", -buyin, score, score - buyin,
            f"参加費: {buyin:,} score"
        )
        return jsonify(web_poker_public(state))
    except Exception:
        app.logger.exception('Poker game start failed'); return jsonify({'error':'poker_start_failed'}),503

@app.route('/api/poker/state')
def web_api_poker_state():
    user=session.get('user')
    if not isinstance(user,dict) or not user.get('id'): return jsonify({'error':'login_required'}),401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE IF NOT EXISTS web_poker_games (user_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                state=web_poker_state(cursor,str(user['id']))
        if not state: return jsonify({'error':'no_game'}),404
        return jsonify(web_poker_public(state))
    except Exception:
        app.logger.exception('Poker state read failed'); return jsonify({'error':'poker_state_failed'}),503

@app.route('/api/poker/action', methods=['POST'])
def web_api_poker_action():
    user=session.get('user')
    if not isinstance(user,dict) or not user.get('id'): return jsonify({'error':'login_required'}),401
    csrf=session.get('web_csrf_token'); supplied=request.headers.get('X-CSRF-Token','')
    if not csrf or not supplied or not secrets.compare_digest(csrf,supplied): return jsonify({'error':'csrf_failed'}),403
    data=request.get_json(silent=True) or {}; action=data.get('action'); amount=data.get('amount',0); uid=str(user['id'])
    if action not in ('FOLD','CHECK','CALL','RAISE'): return jsonify({'error':'invalid_action'}),400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute('CREATE TABLE IF NOT EXISTS web_poker_games (user_id TEXT PRIMARY KEY, state TEXT NOT NULL, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)')
                state=web_poker_state(cursor,uid)
                if not state or state['phase']!='playing': return jsonify({'error':'no_active_game'}),400
                player=state['players'][0]; due=max(0,state['current_bet']-player['round_bet'])
                if action=='CHECK' and due>0: return jsonify({'error':'cannot_check','message':'ベットがあるのでCHECKできないよ'}),400
                if action=='CALL':
                    pay=min(due,player['stack']); player['stack']-=pay; player['round_bet']+=pay; state['pot']+=pay
                elif action=='RAISE':
                    if not isinstance(amount,int) or amount not in (10,50,100,500): return jsonify({'error':'invalid_raise','message':'レイズ額を選んでね'}),400
                    pay=min(player['stack'],due+amount); player['stack']-=pay; player['round_bet']+=pay; state['pot']+=pay; state['current_bet']=player['round_bet']
                elif action=='FOLD': player['folded']=True
                web_poker_advance(state)
                if state['phase']=='finished':
                    payout=next((p['stack'] for p in state['players'] if p['name']==player['name']),0)
                    payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, int(state.get('buyin', 0)), payout)
                    score_before_payout = int(state.get('balance', 0))
                    payout_total = payout + vip_cashback
                    cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),(COALESCE((json_extract(payload, '$.' || json_quote(?))),0)+?)),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",(uid,uid,payout_total,str(SCORES_FILE)))
                    state['balance']+=payout_total
                web_poker_save(cursor,uid,state)
        if state['phase']=='finished':
            score_after_payout = int(state.get('balance', 0))
            net_change = score_after_payout - score_before_payout - int(state.get("buyin", 0))
            record_coin({
                "type": "web_poker_settle", "user_id": uid, "payout": int(payout), "vip_cashback": int(vip_cashback), "is_vip": is_vip,
                "before": score_before_payout, "after": score_after_payout,
                "net_change": net_change, "source": "web",
                "result": state.get('result'),
            })
            result = state.get('result') or {}
            schedule_web_coin_log(
                user, "ポーカー", "ゲーム精算・払い戻し", net_change,
                score_before_payout, score_after_payout,
                f"払い戻し: {int(payout):,} score / VIP還元: {int(vip_cashback):,} score / 勝者: {result.get('winner', '不明')} / 役: {result.get('hand', '不明')} / 最終増減: {net_change:+,} score",
                payout=int(payout)
            )
        return jsonify(web_poker_public(state))
    except Exception:
        app.logger.exception('Poker action failed'); return jsonify({'error':'poker_action_failed'}),503

POKER_MATCH_WAIT_SECONDS = 10
POKER_QUEUE_STALE_SECONDS = 45

def web_poker_ensure_queue(cursor):
    cursor.execute("CREATE TABLE IF NOT EXISTS web_poker_queue (user_id TEXT PRIMARY KEY, display_name TEXT NOT NULL, avatar TEXT, status TEXT NOT NULL DEFAULT 'waiting', room_id TEXT, joined_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("CREATE INDEX IF NOT EXISTS web_poker_queue_status_joined_idx ON web_poker_queue (status, joined_at)")

@app.route("/api/poker/join", methods=["POST"])
def web_api_poker_join():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"): return jsonify({"error": "login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied): return jsonify({"error": "csrf_failed"}), 403
    if not TURSO_DATABASE_URL: return jsonify({"error": "database_unavailable"}), 503
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_poker_ensure_queue(cursor)
                cursor.execute("DELETE FROM web_poker_queue WHERE status = 'waiting' AND joined_at < datetime('now', '-' || ? || ' seconds')", (POKER_QUEUE_STALE_SECONDS,))
                cursor.execute("SELECT status, room_id FROM web_poker_queue WHERE user_id = ?", (uid,))
                own = cursor.fetchone()
                if own and own[0] == 'matched' and own[1]: return jsonify({"ok": True, "state": "matched", "room_id": own[1], "opponent": "human"})
                cursor.execute("SELECT user_id FROM web_poker_queue WHERE status = 'waiting' AND user_id <> ? ORDER BY joined_at ASC LIMIT 1", (uid,))
                other = cursor.fetchone()
                if other:
                    room = secrets.token_urlsafe(9)
                    cursor.execute("UPDATE web_poker_queue SET status = 'matched', room_id = ?, updated_at = CURRENT_TIMESTAMP WHERE user_id IN (?, ?)", (room, uid, other[0]))
                    return jsonify({"ok": True, "state": "matched", "room_id": room, "opponent": "human"})
                cursor.execute("INSERT INTO web_poker_queue (user_id, display_name, avatar, status, room_id, joined_at, updated_at) VALUES (?, ?, ?, 'waiting', NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP) ON CONFLICT (user_id) DO UPDATE SET display_name = EXCLUDED.display_name, avatar = EXCLUDED.avatar, status = 'waiting', room_id = NULL, joined_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP", (uid, user.get("display_name") or user.get("username") or "Player", user.get("avatar")))
        return jsonify({"ok": True, "state": "waiting", "wait_seconds": POKER_MATCH_WAIT_SECONDS})
    except Exception:
        app.logger.exception("Poker matchmaking join failed")
        return jsonify({"error": "matchmaking_unavailable"}), 503

@app.route("/api/poker/status")
def web_api_poker_status():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"): return jsonify({"error": "login_required"}), 401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_poker_ensure_queue(cursor)
                cursor.execute("SELECT status, room_id, joined_at FROM web_poker_queue WHERE user_id = ?", (str(user["id"]),))
                row = cursor.fetchone()
                if not row: return jsonify({"ok": True, "state": "idle"})
                status, room, joined = row
                if status == 'waiting' and (datetime.now(timezone.utc) - joined).total_seconds() >= POKER_MATCH_WAIT_SECONDS:
                    cursor.execute("UPDATE web_poker_queue SET status = 'npc', updated_at = CURRENT_TIMESTAMP WHERE user_id = ? AND status = 'waiting'", (str(user["id"]),))
                    status = 'npc'
        if status == 'matched': return jsonify({"ok": True, "state": "matched", "room_id": room, "opponent": "human"})
        if status == 'npc': return jsonify({"ok": True, "state": "npc", "opponents": 5})
        return jsonify({"ok": True, "state": status})
    except Exception:
        app.logger.exception("Poker matchmaking status failed")
        return jsonify({"error": "matchmaking_unavailable"}), 503

@app.route("/api/poker/leave", methods=["POST"])
def web_api_poker_leave():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"): return jsonify({"error": "login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied): return jsonify({"error": "csrf_failed"}), 403
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                web_poker_ensure_queue(cursor)
                cursor.execute("DELETE FROM web_poker_queue WHERE user_id = ? AND status = 'waiting'", (str(user["id"]),))
        return jsonify({"ok": True})
    except Exception:
        app.logger.exception("Poker matchmaking leave failed")
        return jsonify({"error": "matchmaking_unavailable"}), 503


# ==================================================
# Web Blackjack: Turso共有スコアを使う1人用BJ
# ==================================================
def web_bj_draw(deck):
    return deck.pop()

def web_bj_value(cards):
    total = 0
    aces = 0
    for card in cards:
        rank = card["rank"]
        if rank == "A":
            total += 11
            aces += 1
        elif rank in ("J", "Q", "K"):
            total += 10
        else:
            total += int(rank)
    while total > 21 and aces:
        total -= 10
        aces -= 1
    return total

def web_bj_new_deck():
    ranks = ["A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K"]
    suits = ["♠", "♥", "♦", "♣"]
    deck = [{"rank": r, "suit": s} for s in suits for r in ranks]
    random.shuffle(deck)
    return deck

def web_bj_public(state):
    return {
        "ok": True, "round_id": state.get("round_id"), "phase": state["phase"], "bet": state["bet"],
        "player": state["player"], "dealer": ([state["dealer"][0], {"hidden": True}] if state["phase"] == "playing" and len(state["dealer"]) > 1 else state["dealer"]),
        "dealer_hidden": state["phase"] == "playing",
        "player_total": web_bj_value(state["player"]),
        "dealer_total": None if state["phase"] == "playing" else web_bj_value(state["dealer"]),
        "message": state.get("message", ""), "result": state.get("result"),
        "balance": state.get("balance"), "deck_remaining": len(state.get("deck", [])),
        "discard_count": len(state.get("discard", [])),
        "player_hands": state.get("hands", [state["player"]]),
        "hand_bets": state.get("hand_bets", [state["bet"]]),
        "active_hand": state.get("active_hand", 0),
        "hand_done": state.get("hand_done", [False])
    }

def web_bj_get_state(cursor, uid):
    cursor.execute("SELECT state FROM web_blackjack_games WHERE user_id=?", (uid,))
    row = cursor.fetchone()
    if not row:
        return None
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])

def web_bj_save(cursor, uid, state):
    cursor.execute("""
        INSERT INTO web_blackjack_games (user_id,state,updated_at)
        VALUES (?,?,CURRENT_TIMESTAMP)
        ON CONFLICT (user_id) DO UPDATE SET state=EXCLUDED.state,updated_at=CURRENT_TIMESTAMP
    """, (uid, json.dumps(state, ensure_ascii=False)))

def web_bj_settle(cursor, uid, state, outcome):
    if not state.get("cards_discarded"):
        discard = state.setdefault("discard", [])
        hands = state.get("hands") or [state.get("player", [])]
        for hand in hands:
            discard.extend(hand)
        discard.extend(state.get("dealer", []))
        state["cards_discarded"] = True
    payout = 0
    if outcome == "win":
        payout = state["bet"] * 2
    elif outcome == "blackjack":
        payout = state["bet"] * 5 // 2
    elif outcome == "push":
        payout = state["bet"]
    payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, int(state.get("bet", 0)), payout)
    currency = state.get("currency", "OWO")
    current = bj_room_score(cursor, uid, currency)
    after = current + payout + vip_cashback
    bj_room_set_score(cursor, uid, after, currency)
    state["balance"] = after
    state["phase"] = "finished"
    state["result"] = {"outcome": outcome, "payout": payout, "vip_cashback": vip_cashback, "is_vip": is_vip, "net": payout + vip_cashback - state["bet"]}
    web_bj_save(cursor, uid, state)

@app.route("/api/blackjack/wager", methods=["POST"])
def web_api_blackjack_wager():
    """Debit a placed 3D Blackjack chip immediately from the shared in-game score."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    payload = request.get_json(silent=True) or {}
    amount = payload.get("amount")
    if isinstance(amount, bool) or not isinstance(amount, int) or amount not in (5, 25, 100, 500, 1000, 5000, 10000):
        return jsonify({"error":"invalid_wager","message":"チップ額が正しくありません。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                score = excavation_read_score(cursor, uid, "OWO", lock=True)
                if score < amount:
                    return jsonify({"error":"insufficient_balance","message":"残高が足りません。","balance":score}), 400
                after = score - amount
                excavation_write_score(cursor, uid, "OWO", after)
        return jsonify({"ok":True,"balance":after,"deducted":amount,"currency":"OWO"})
    except Exception:
        app.logger.exception("3D Blackjack chip wager failed")
        return jsonify({"error":"wager_unavailable","message":"チップを賭けられませんでした。"}), 503


@app.route("/api/blackjack/start", methods=["POST"])
def web_api_blackjack_start():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    bet = data.get("bet")
    table_id = str(data.get("table_id", "standard-1"))
    table_limits = {
        "beginner-1": 100, "beginner-2": 250, "beginner-3": 500,
        "standard-1": 1000, "standard-2": 5000, "standard-3": 10000,
        "high-1": 50000, "high-2": 250000, "high-3": 100000000, "3d-test": 100000000,
    }
    table_max = table_limits.get(table_id)
    if table_max is None:
        return jsonify({"error":"invalid_table","message":"テーブルを選び直してね。"}), 400
    if table_id.startswith("high-"):
        try:
            if not web_member_has_blackjack_vip(user["id"]):
                return jsonify({"error":"vip_required","message":"HIGH TABLEは指定サーバーのVIPロール所持者限定です。"}), 403
        except (HTTPError, URLError, TimeoutError, ValueError):
            app.logger.exception("Could not verify Blackjack VIP role")
            return jsonify({"error":"vip_check_unavailable","message":"VIP確認に失敗しました。少し時間をおいて再試行してください。"}), 503
    if isinstance(bet, bool) or not isinstance(bet, int) or bet < 5 or bet > table_max:
        return jsonify({"error":"invalid_bet","message":f"このテーブルのBET上限は{table_max:,}スコアだよ。"}), 400
    uid = str(user["id"])
    try:
        player = []
        dealer = []
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                previous = web_bj_get_state(cursor, uid)
                # A disconnected browser can leave the legacy per-user round marked
                # as playing forever. Void that abandoned round as a push (refund the
                # original stake) so it cannot block the shared online table flow.
                if previous and previous.get("phase") == "playing":
                    web_bj_settle(cursor, uid, previous, "push")
                deck = list(previous.get("deck", [])) if previous else web_bj_new_deck()
                discard = list(previous.get("discard", [])) if previous else []
                if previous and not previous.get("cards_discarded"):
                    discard.extend(previous.get("player", []))
                    discard.extend(previous.get("dealer", []))
                if len(deck) < 15:
                    deck.extend(discard)
                    random.shuffle(deck)
                    discard = []
                player = [web_bj_draw(deck), web_bj_draw(deck)]
                dealer = [web_bj_draw(deck), web_bj_draw(deck)]
                state = {"round_id":secrets.token_hex(12),"phase":"playing","bet":bet,"table_id":table_id,"deck":deck,"discard":discard,"player":player,"dealer":dealer,
                         "message":"HIT・STAND・DOUBLEを選んでね。","result":None}
                currency = "OWO"
                score = bj_room_score(cursor, uid, currency)
                if score < bet:
                    return jsonify({"error":"insufficient_score","message":"OWOスコアが足りないよ。","balance":score}), 400
                after = score - bet
                bj_room_set_score(cursor, uid, after, currency)
                state["currency"] = currency
                state["balance"] = after
                if web_bj_value(player) == 21 or web_bj_value(dealer) == 21:
                    outcome = "push" if web_bj_value(player) == web_bj_value(dealer) else ("blackjack" if web_bj_value(player) == 21 else "lose")
                    web_bj_settle(cursor, uid, state, outcome)
                    state["message"] = {"push":"引き分け。賭けチップを返却したよ。","blackjack":"ブラックジャック！","lose":"ディーラーのブラックジャック。"}[outcome]
                else:
                    web_bj_save(cursor, uid, state)
        return jsonify(web_bj_public(state))
    except Exception:
        app.logger.exception("Blackjack start failed")
        return jsonify({"error":"blackjack_unavailable","message":"BJを開始できませんでした。"}), 503

@app.route("/api/blackjack/settle", methods=["POST"])
def web_api_blackjack_settle():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    round_id = str(data.get("round_id") or "")
    player_total = data.get("player_total")
    dealer_total = data.get("dealer_total")
    if not round_id or any(isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 100 for v in (player_total, dealer_total)):
        return jsonify({"error":"invalid_settlement","message":"精算データが正しくありません。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state = web_bj_get_state(cursor, uid)
                if not state or state.get("round_id") != round_id:
                    return jsonify({"error":"round_not_found","message":"対象ラウンドが見つかりません。"}), 409
                if state.get("phase") == "playing":
                    if player_total > 21 or (dealer_total <= 21 and player_total < dealer_total):
                        outcome = "lose"
                    elif player_total == dealer_total:
                        outcome = "push"
                    else:
                        outcome = "win"
                    web_bj_settle(cursor, uid, state, outcome)
                elif state.get("phase") != "finished":
                    return jsonify({"error":"round_not_active","message":"このラウンドは精算できません。"}), 409
        result = web_bj_public(state)
        result["round_id"] = round_id
        return jsonify(result)
    except Exception:
        app.logger.exception("Blackjack settlement failed")
        return jsonify({"error":"blackjack_settlement_failed","message":"ゲームを精算できませんでした。"}), 503


@app.route("/api/blackjack/state")
def web_api_blackjack_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required"}), 401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_get_state(cursor, str(user["id"]))
        if not state:
            return jsonify({"error":"no_game"}), 404
        return jsonify(web_bj_public(state))
    except Exception:
        app.logger.exception("Blackjack state failed")
        return jsonify({"error":"blackjack_state_failed"}), 503

@app.route("/api/blackjack/action", methods=["POST"])
def web_api_blackjack_action():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required"}), 401
    csrf = session.get("web_csrf_token")
    supplied = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
        return jsonify({"error":"csrf_failed"}), 403
    action = (request.get_json(silent=True) or {}).get("action")
    if action not in ("HIT", "STAND", "DOUBLE", "SPLIT"):
        return jsonify({"error":"invalid_action"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_games (user_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_get_state(cursor, uid)
                if not state or state["phase"] != "playing":
                    return jsonify({"error":"no_active_game","message":"進行中のゲームがないよ。"}), 400
                hands = state.setdefault("hands", [state["player"]])
                bets = state.setdefault("hand_bets", [state["bet"]])
                done = state.setdefault("hand_done", [False] * len(hands))
                active = int(state.setdefault("active_hand", 0))
                if action == "SPLIT":
                    hand = hands[active]
                    if len(hands) != 1 or len(hand) != 2 or hand[0]["rank"] != hand[1]["rank"]:
                        return jsonify({"error":"split_unavailable","message":"同じ数字の2枚が最初の手札にあるときだけスプリットできるよ。"}), 400
                    extra = bets[active]
                    cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?", (uid, str(SCORES_FILE)))
                    row = cursor.fetchone()
                    score = int(row[0]) if row and row[0] is not None else 0
                    if score < extra:
                        return jsonify({"error":"insufficient_score","message":"スプリット分の残高が足りないよ。","balance":score}), 400
                    after = score - extra
                    cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?", (uid, after, str(SCORES_FILE)))
                    state["balance"] = after
                    first, second = hand
                    hands = [[first, web_bj_draw(state["deck"])], [second, web_bj_draw(state["deck"])]]
                    bets = [extra, extra]
                    done = [False, False]
                    state["hands"], state["hand_bets"], state["hand_done"], state["active_hand"] = hands, bets, done, 0
                    state["bet"] = sum(bets)
                    state["player"] = hands[0]
                    state["message"] = "スプリット！1枚目の手札をプレイしてね。"
                else:
                    if active >= len(hands) or done[active]:
                        return jsonify({"error":"hand_complete","message":"この手札は終了しているよ。"}), 400
                    hand = hands[active]
                    if action == "DOUBLE":
                        if len(hand) != 2:
                            return jsonify({"error":"double_unavailable","message":"DOUBLEは各手札の最初の2枚のときだけ使えるよ。"}), 400
                        extra = bets[active]
                        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?", (uid, str(SCORES_FILE)))
                        row = cursor.fetchone()
                        score = int(row[0]) if row and row[0] is not None else 0
                        if score < extra:
                            return jsonify({"error":"insufficient_score","message":"DOUBLE分の残高が足りないよ。","balance":score}), 400
                        after = score - extra
                        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?", (uid, after, str(SCORES_FILE)))
                        state["balance"] = after
                        bets[active] += extra
                        hand.append(web_bj_draw(state["deck"]))
                        done[active] = True
                    elif action == "HIT":
                        hand.append(web_bj_draw(state["deck"]))
                        if web_bj_value(hand) >= 21:
                            done[active] = True
                    elif action == "STAND":
                        done[active] = True
                    state["hands"], state["hand_bets"], state["hand_done"] = hands, bets, done
                    next_hand = next((i for i, is_done in enumerate(done) if not is_done), None)
                    if next_hand is not None:
                        state["active_hand"] = next_hand
                        state["player"] = hands[next_hand]
                        state["bet"] = sum(bets)
                        state["message"] = f"{next_hand + 1}枚目の手札をプレイしてね。"
                    else:
                        while web_bj_value(state["dealer"]) < 17:
                            state["dealer"].append(web_bj_draw(state["deck"]))
                        dealer_total = web_bj_value(state["dealer"])
                        outcomes, payout = [], 0
                        for player_hand, hand_bet in zip(hands, bets):
                            total = web_bj_value(player_hand)
                            if total > 21:
                                outcome, hand_payout = "lose", 0
                            elif dealer_total > 21 or total > dealer_total:
                                outcome, hand_payout = "win", hand_bet * 2
                            elif total == dealer_total:
                                outcome, hand_payout = "push", hand_bet
                            else:
                                outcome, hand_payout = "lose", 0
                            outcomes.append({"outcome":outcome,"payout":hand_payout,"bet":hand_bet})
                            payout += hand_payout
                        payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, sum(bets), payout)
                        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?", (uid, str(SCORES_FILE)))
                        row = cursor.fetchone()
                        score = int(row[0]) if row and row[0] is not None else 0
                        after = score + payout + vip_cashback
                        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?", (uid, after, str(SCORES_FILE)))
                        state["balance"] = after
                        state["phase"] = "finished"
                        state["result"] = {"outcome":"win" if any(x["outcome"]=="win" for x in outcomes) else ("push" if all(x["outcome"]=="push" for x in outcomes) else "lose"),"payout":payout,"vip_cashback":vip_cashback,"is_vip":is_vip,"net":payout+vip_cashback-sum(bets),"hands":outcomes}
                        state["message"] = "2つの手札の勝敗が決まったよ。" if len(hands)>1 else {"win":"勝ち！","push":"引き分け。","lose":"ディーラーの勝ち。"}[state["result"]["outcome"]]
                        state["bet"] = sum(bets)
                    state["hands"], state["hand_bets"], state["hand_done"] = hands, bets, done
                    state["player"] = hands[state.get("active_hand", 0)] if state["phase"] == "playing" else hands[0]
                web_bj_save(cursor, uid, state)
        result = web_bj_public(state)
        result["player_hands"] = state.get("hands", [state["player"]])
        result["hand_bets"] = state.get("hand_bets", [state["bet"]])
        result["active_hand"] = state.get("active_hand", 0)
        result["hand_done"] = state.get("hand_done", [False])
        return jsonify(result)
    except Exception:
        app.logger.exception("Blackjack action failed")
        return jsonify({"error":"blackjack_action_failed","message":"操作を処理できませんでした。"}), 503




# Shared blackjack table seating (5 seats per table).
def web_bj_room_read(cursor, table_id):
    cursor.execute("SELECT state FROM web_blackjack_rooms WHERE table_id=?", (table_id,))
    row = cursor.fetchone()
    if not row:
        return {"table_id": table_id, "phase": "waiting", "seats": [], "queue": [], "updated_at": None}
    return row[0] if isinstance(row[0], dict) else json.loads(row[0])

def web_bj_room_save(cursor, table_id, state):
    cursor.execute("""
        INSERT INTO web_blackjack_rooms(table_id,state,updated_at)
        VALUES(?,?,CURRENT_TIMESTAMP)
        ON CONFLICT(table_id) DO UPDATE SET state=EXCLUDED.state,updated_at=CURRENT_TIMESTAMP
    """, (table_id, json.dumps(state, ensure_ascii=False)))

def web_bj_room_public(state, uid=None):
    seats = state.get("seats", [])
    return {
        "ok": True, "table_id": state.get("table_id"),
        "phase": state.get("phase", "waiting"),
        "seat_count": len(seats), "seat_limit": 5,
        "my_seat": next((i + 1 for i, seat in enumerate(seats) if seat.get("user_id") == uid), None),
        "seats": [{"seat": i + 1, "user_id": s.get("user_id"),
                   "name": s.get("name", "PLAYER"), "status": s.get("status", "seated")}
                  for i, s in enumerate(seats)],
        "queue_count": len(state.get("queue", []))
    }

def web_bj_room_auth(require_csrf=False):
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return None, (jsonify({"error":"login_required","message":"Discordログインが必要です。"}), 401)
    if require_csrf:
        csrf = session.get("web_csrf_token")
        supplied = request.headers.get("X-CSRF-Token", "")
        if not csrf or not supplied or not secrets.compare_digest(csrf, supplied):
            return None, (jsonify({"error":"csrf_failed"}), 403)
    return user, None

@app.route("/api/blackjack/room")
def web_api_blackjack_room():
    user, error = web_bj_room_auth()
    if error: return error
    table_id = str(request.args.get("table_id", "standard-1"))
    allowed = {"beginner-1","beginner-2","beginner-3","standard-1","standard-2","standard-3","high-1","high-2","high-3","3d-test"}
    if table_id not in allowed: return jsonify({"error":"invalid_table"}), 400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_room_read(cursor, table_id)
                bj_room_evict_idle_players(state)
                web_bj_room_save(cursor, table_id, state)
        return jsonify(web_bj_room_public(state, str(user["id"])))
    except Exception:
        app.logger.exception("Blackjack room read failed")
        return jsonify({"error":"room_unavailable","message":"テーブル情報を取得できませんでした。"}), 503

@app.route("/api/blackjack/join", methods=["POST"])
def web_api_blackjack_join():
    user, error = web_bj_room_auth(True)
    if error: return error
    data = request.get_json(silent=True) or {}
    table_id = str(data.get("table_id", "standard-1"))
    allowed = {"beginner-1","beginner-2","beginner-3","standard-1","standard-2","standard-3","high-1","high-2","high-3","3d-test"}
    if table_id not in allowed: return jsonify({"error":"invalid_table"}), 400
    if table_id.startswith("high-"):
        try:
            if not web_member_has_blackjack_vip(user["id"]):
                return jsonify({"error":"vip_required","message":"HIGH TABLEはVIP限定です。"}), 403
        except (HTTPError, URLError, TimeoutError, ValueError):
            app.logger.exception("Blackjack VIP check failed")
            return jsonify({"error":"vip_check_unavailable","message":"VIP確認に失敗しました。"}), 503
    uid = str(user["id"])
    name = str(user.get("global_name") or user.get("username") or "PLAYER")[:32]
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                cursor.execute("INSERT INTO web_blackjack_rooms(table_id,state) VALUES(?,?) ON CONFLICT(table_id) DO NOTHING",
                               (table_id, json.dumps({"table_id":table_id,"phase":"waiting","seats":[],"queue":[]})))
                state = web_bj_room_read(cursor, table_id)
                bj_room_evict_idle_players(state)
                seats = state.setdefault("seats", [])
                queue = state.setdefault("queue", [])

                # A finished round becomes the next lobby only when someone requests PLAY.
                if state.get("phase") == "finished":
                    # Give players who queued during the completed round first access
                    # to the next round, then retain previous seated players in free seats.
                    queued_ids = set()
                    next_seats = []
                    for queued in queue:
                        qid = str(queued.get("user_id"))
                        if qid and qid not in queued_ids and len(next_seats) < BJ_ROOM_MAX_PLAYERS:
                            queued_ids.add(qid)
                            next_seats.append({"user_id":qid,"name":queued.get("name","PLAYER"),
                                               "status":"seated","bet":0,"hands":[],"hand_bets":[],
                                               "hand_done":[],"active_hand":0,"result":None,"payout":0})
                    for old_player in seats:
                        oid = str(old_player.get("user_id"))
                        if oid and oid not in queued_ids and len(next_seats) < BJ_ROOM_MAX_PLAYERS:
                            next_seats.append(old_player)
                    state["seats"] = seats = next_seats
                    state["queue"] = queue = [q for q in queue if str(q.get("user_id")) not in queued_ids]
                    state["phase"] = "waiting"
                    state["results"] = []
                    state["dealer"] = []
                    state["deck"] = []
                    state["deadline"] = None
                    state["settled"] = False
                    state["turn_index"] = 0
                    state["message"] = "次のラウンドの参加受付中"
                    for old_player in seats:
                        old_player.update({"status":"seated","bet":0,"hands":[],"hand_bets":[],
                                           "hand_done":[],"active_hand":0,"result":None,"payout":0})

                # Promote queued PLAY requests into any vacant seats before admitting new users.
                while queue and len(seats) < BJ_ROOM_MAX_PLAYERS:
                    queued = queue.pop(0)
                    if not any(x.get("user_id") == queued.get("user_id") for x in seats):
                        seats.append({"user_id":str(queued["user_id"]),"name":queued.get("name","PLAYER"),
                                      "status":"seated","bet":0,"hands":[],"hand_bets":[],
                                      "hand_done":[],"active_hand":0,"result":None,"payout":0})

                if any(x.get("user_id") == uid for x in seats):
                    pass
                elif any(x.get("user_id") == uid for x in queue):
                    pass
                elif state.get("phase") == "playing":
                    queue.append({"user_id":uid,"name":name,"status":"next_round",
                                  "joined_at":datetime.now(timezone.utc).timestamp()})
                elif len(seats) < BJ_ROOM_MAX_PLAYERS:
                    seats.append({"user_id":uid,"name":name,"status":"seated","bet":0,
                                  "hands":[],"hand_bets":[],"hand_done":[],"active_hand":0,
                                  "joined_at":datetime.now(timezone.utc).timestamp()})
                    if state.get("phase") == "betting":
                        # A new player joining during the solo 5-second grace period
                        # reopens the normal 15-second shared BET window.
                        state["deadline"] = (datetime.now(timezone.utc) + timedelta(seconds=BJ_BET_WINDOW_SECONDS)).timestamp()
                        state["message"] = "新しい参加者が入りました。BET受付中"
                else:
                    return jsonify({"error":"table_full","message":"このテーブルは満席です。"}), 409

                web_bj_room_save(cursor, table_id, state)
        return jsonify(web_bj_room_public(state, uid))
    except Exception:
        app.logger.exception("Blackjack join failed")
        return jsonify({"error":"join_failed","message":"席を確保できませんでした。"}), 503

@app.route("/api/blackjack/leave", methods=["POST"])
def web_api_blackjack_leave():
    user, error = web_bj_room_auth(True)
    if error: return error
    data = request.get_json(silent=True) or {}
    table_id = str(data.get("table_id", "standard-1"))
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
                state = web_bj_room_read(cursor, table_id)
                if state.get("phase") == "playing":
                    return jsonify({"error":"round_active","message":"ラウンド中は席を離れられません。"}), 409
                state["seats"] = [s for s in state.get("seats", []) if s.get("user_id") != uid]
                state["queue"] = [s for s in state.get("queue", []) if s.get("user_id") != uid]
                while state.get("queue") and len(state.get("seats", [])) < 5:
                    queued = state["queue"].pop(0)
                    state["seats"].append({"user_id":queued["user_id"],"name":queued.get("name","PLAYER"),
                                           "status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],"active_hand":0})
                web_bj_room_save(cursor, table_id, state)
        return jsonify(web_bj_room_public(state, uid))
    except Exception:
        app.logger.exception("Blackjack leave failed")
        return jsonify({"error":"leave_failed"}), 503




# ==================================================
# Shared multiplayer Blackjack room engine
# ==================================================
BJ_TABLE_LIMITS = {
    "beginner-1": 100, "beginner-2": 250, "beginner-3": 500,
    "standard-1": 1000, "standard-2": 5000, "standard-3": 10000,
    "high-1": 50000, "high-2": 250000, "high-3": 100000000,
    "3d-test": 100000000,
}
BJ_ROOM_MAX_PLAYERS = 5
BJ_BET_WINDOW_SECONDS = 15
BJ_SOLO_BET_WINDOW_SECONDS = 10
BJ_TURN_SECONDS = 15

def bj_room_default(table_id):
    return {"table_id": table_id, "phase": "waiting", "seats": [], "queue": [],
            "round_id": 0, "deck": [], "dealer": [], "turn_index": 0,
            "deadline": None, "message": "PLAYで席を確保してね", "results": []}

def bj_room_score(cursor, uid, currency="$"):
    if currency == "OWO":
        cursor.execute("INSERT INTO web_owo_balances (user_id, balance) VALUES (?, 0) ON CONFLICT (user_id) DO NOTHING", (str(uid),))
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (str(uid),))
    else:
        cursor.execute("SELECT json_extract(payload, '$.' || json_quote(?)) FROM bot_json_data WHERE data_key=?",
                       (str(uid), str(SCORES_FILE)))
    row = cursor.fetchone()
    return int(row[0]) if row and row[0] is not None else 0

def bj_room_set_score(cursor, uid, value, currency="$"):
    if currency == "OWO":
        cursor.execute("UPDATE web_owo_balances SET balance=?, updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                       (int(value), str(uid)))
    else:
        cursor.execute("UPDATE bot_json_data SET payload=json_set(payload,'$.' || json_quote(?),?),updated_at=CURRENT_TIMESTAMP WHERE data_key=?",
                       (str(uid), int(value), str(SCORES_FILE)))

def bj_room_public(state, uid):
    seats = state.get("seats", [])
    me = next((p for p in seats if p.get("user_id") == uid), None)
    now = datetime.now(timezone.utc).timestamp()
    public_players = []
    for i, p in enumerate(seats):
        is_me = p.get("user_id") == uid
        hands = p.get("hands", [])
        public_players.append({
            "seat": i + 1, "user_id": p.get("user_id") if is_me else None,
            "name": p.get("name", "PLAYER"), "status": p.get("status", "seated"),
            "bet": int(p.get("bet") or 0), "has_bet": bool(p.get("bet")), "currency": p.get("currency", "$"),
            "is_turn": state.get("phase") == "playing" and p.get("status") == "playing" and not p.get("pending_action"),
            "hand_count": len(hands[0]) if hands else 0, "hands": hands,
            "hand_values": [web_bj_value(h) for h in hands],
            "active_hand": p.get("active_hand", 0) if is_me else None,
            "hand_done": p.get("hand_done", []) if is_me else [],
            "result": p.get("result") if is_me else None,
            "payout": p.get("payout") if is_me else None,
            "balance": p.get("balance") if is_me else None,
        })
    return {
        "ok": True, "table_id": state.get("table_id"), "round_id": int(state.get("round_id", 0)),
        "action_round": int(state.get("action_round", 0)), "phase": state.get("phase", "waiting"),
        "seat_count": len(seats), "seat_limit": BJ_ROOM_MAX_PLAYERS,
        "my_seat": next((i + 1 for i,p in enumerate(seats) if p.get("user_id")==uid), None),
        "my_queue": any(q.get("user_id")==uid for q in state.get("queue", [])),
        "queue_count": len(state.get("queue", [])),
        "queue": [{"name": q.get("name","PLAYER")} for q in state.get("queue", [])],
        "players": public_players,
        "seats": [{"seat":i+1,"name":p.get("name","PLAYER"),"user_id":p.get("user_id") if p.get("user_id")==uid else None,"status":p.get("status","seated")} for i,p in enumerate(seats)],
        "dealer": ([state["dealer"][0], {"hidden": True}] if state.get("phase") == "playing" and len(state.get("dealer", [])) > 1 else state.get("dealer", [])),
        "dealer_hidden": state.get("phase") == "playing",
        "dealer_total": None if state.get("phase") == "playing" else (web_bj_value(state.get("dealer", [])) if state.get("dealer") else None),
        "current_turn": "全プレイヤー同時選択" if state.get("phase") == "playing" else None,
        "deadline": state.get("deadline"),
        "seconds_left": max(0, int(float(state.get("deadline") or now)-now)) if state.get("phase") == "playing" and state.get("deadline") else (max(0, int((state.get("deadline") or now)-now)) if state.get("deadline") else None),
        "bet_window_seconds": (BJ_SOLO_BET_WINDOW_SECONDS if len(seats) == 1 else BJ_BET_WINDOW_SECONDS) if state.get("phase") == "betting" else None,
        "message": state.get("message",""), "my_player": me,
        "my_turn": bool(me and state.get("phase")=="playing" and me.get("status")=="playing" and not me.get("pending_action")),
        "my_acted": bool(me and me.get("pending_action")),
        "results": state.get("results", []),
    }
def bj_room_ensure(cursor, table_id):
    cursor.execute("CREATE TABLE IF NOT EXISTS web_blackjack_rooms (table_id TEXT PRIMARY KEY,state TEXT NOT NULL,updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("INSERT INTO web_blackjack_rooms(table_id,state) VALUES(?,?) ON CONFLICT(table_id) DO NOTHING",
                   (table_id, json.dumps(bj_room_default(table_id))))
    return web_bj_room_read(cursor, table_id)

BJ_IDLE_DEAL_SECONDS = 180

def bj_room_evict_idle_players(state):
    """Remove players who have occupied a seat for 3 minutes without submitting a BET/DEAL."""
    now = datetime.now(timezone.utc).timestamp()
    seats = state.setdefault("seats", [])
    queue = state.setdefault("queue", [])

    kept_seats = []
    removed = []
    for player in seats:
        if player.get("status", "seated") == "seated" and int(player.get("bet") or 0) < 5 and not player.get("hands"):
            joined_at = player.get("joined_at")
            if not joined_at:
                player["joined_at"] = now
                kept_seats.append(player)
                continue
            last_activity = float(player.get("last_activity_at") or joined_at)
            if now - last_activity >= BJ_IDLE_DEAL_SECONDS:
                removed.append(player.get("name", "PLAYER"))
                continue
        kept_seats.append(player)
    state["seats"] = seats = kept_seats

    kept_queue = []
    for player in queue:
        queued_at = player.get("joined_at") or player.get("queued_at")
        if not queued_at:
            player["joined_at"] = now
            kept_queue.append(player)
            continue
        if now - float(queued_at) >= BJ_IDLE_DEAL_SECONDS:
            continue
        kept_queue.append(player)
    state["queue"] = kept_queue

    while state["queue"] and len(seats) < BJ_ROOM_MAX_PLAYERS and state.get("phase") != "playing":
        queued = state["queue"].pop(0)
        seats.append({"user_id":str(queued["user_id"]),"name":queued.get("name","PLAYER"),
                      "status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],
                      "active_hand":0,"joined_at":queued.get("joined_at") or queued.get("queued_at") or now})

    if removed:
        state["message"] = "DEAL未操作のプレイヤーを3分経過で退出させました"
    return bool(removed)

def bj_room_finish_turn(state):
    """Finish one shared action window, then either open the next one or reveal the dealer."""
    now = datetime.now(timezone.utc).timestamp()
    seats = state["seats"]
    for p in seats:
        if p.get("status") != "playing":
            continue
        while p.get("active_hand", 0) < len(p.get("hands", [])) and p["hand_done"][p["active_hand"]]:
            p["active_hand"] += 1
        if p["active_hand"] >= len(p["hands"]):
            p["status"] = "done"
            p.pop("pending_action", None)
            p.pop("_balance_for_action", None)
    if any(p.get("status") == "playing" for p in seats):
        state["action_round"] = int(state.get("action_round", 0)) + 1
        state["deadline"] = now + BJ_TURN_SECONDS
        for p in seats:
            if p.get("status") == "playing":
                p.pop("pending_action", None)
                p.pop("_balance_for_action", None)
        state["message"] = "全プレイヤー同時に操作受付中"
        return
    # Reveal and play the dealer only after every player's hand is complete.
    while web_bj_value(state["dealer"]) < 17:
        state["dealer"].append(web_bj_draw(state["deck"]))
    dealer_total = web_bj_value(state["dealer"])
    results = []
    for p in seats:
        payout = 0
        outcomes = []
        for hand, bet in zip(p["hands"], p["hand_bets"]):
            total = web_bj_value(hand)
            natural = len(hand) == 2 and total == 21
            dealer_natural = len(state["dealer"]) == 2 and dealer_total == 21
            if natural and not dealer_natural: outcome, amount = "blackjack", bet * 5 // 2
            elif natural and dealer_natural: outcome, amount = "push", bet
            elif total > 21 or (dealer_total <= 21 and total < dealer_total): outcome, amount = "lose", 0
            elif total == dealer_total: outcome, amount = "push", bet
            else: outcome, amount = "win", bet * 2
            payout += amount
            outcomes.append({"outcome": outcome, "bet": bet, "payout": amount, "total": total})
        payout += int(p.get("side_bet_payout", 0))
        p["payout"], p["result"], p["status"] = payout, {"hands": outcomes, "side_bets": p.get("side_bet_results", {})}, "finished"
        p.pop("pending_action", None)
        p.pop("_balance_for_action", None)
        results.append({"name": p["name"], "outcomes": outcomes, "payout": payout})
    state["phase"], state["deadline"], state["results"] = "finished", None, results
    queue = state.setdefault("queue", [])
    while queue and len(state["seats"]) < BJ_ROOM_MAX_PLAYERS:
        queued = queue.pop(0)
        state["seats"].append({"user_id":queued["user_id"],"name":queued.get("name","PLAYER"),"status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],"active_hand":0})
    state["message"] = "ラウンド終了"
def bj_room_apply_action(state, p, action, automatic=False):
    hi = p["active_hand"]
    hand = p["hands"][hi]
    bet = p["hand_bets"][hi]
    if action == "HIT":
        hand.append(web_bj_draw(state["deck"]))
        if web_bj_value(hand) >= 21: p["hand_done"][hi] = True
    elif action == "STAND":
        p["hand_done"][hi] = True
    elif action == "DOUBLE":
        if len(hand) != 2: raise ValueError("DOUBLEは最初の2枚だけ使えるよ。")
        if not automatic:
            bal = bj_room_score_for_player(p)
            if bal < bet: raise ValueError("DOUBLE分のスコアが足りないよ。")
            p["balance"] = bal - bet
        p["hand_bets"][hi] += bet
        hand.append(web_bj_draw(state["deck"]))
        p["hand_done"][hi] = True
    elif action == "SPLIT":
        if len(hand) != 2 or hand[0]["rank"] != hand[1]["rank"] or len(p["hands"]) != 1:
            raise ValueError("同じ数字の2枚のときだけSPLITできるよ。")
        if not automatic:
            bal = bj_room_score_for_player(p)
            if bal < bet: raise ValueError("SPLIT分のスコアが足りないよ。")
            p["balance"] = bal - bet
        first, second = hand
        p["hands"] = [[first, web_bj_draw(state["deck"])], [second, web_bj_draw(state["deck"])]]
        p["hand_bets"] = [bet, bet]
        p["hand_done"] = [False, False]
        p["active_hand"] = 0
    else:
        raise ValueError("操作が無効です。")

def bj_room_score_for_player(p):
    return int(p.get("_balance_for_action", 0))

def bj_room_auto_action(state, p):
    if p.get("status") != "playing":
        return
    hi = int(p.get("active_hand", 0))
    if hi < len(p.get("hand_done", [])):
        p["hand_done"][hi] = True
    p.pop("pending_action", None)

def bj_room_process_action_round(cursor, state, timed_out=False):
    """Apply each player's submitted choice as one shared round; missing choices become STAND."""
    for p in state.get("seats", []):
        if p.get("status") != "playing":
            continue
        action = p.pop("pending_action", None)
        if action is None:
            if timed_out:
                hi = int(p.get("active_hand", 0))
                if hi < len(p.get("hand_done", [])):
                    p["hand_done"][hi] = True
        else:
            # DOUBLE/SPLIT extra score was already debited when the choice was submitted.
            bj_room_apply_action(state, p, action, automatic=True)
        p.pop("_balance_for_action", None)
    bj_room_finish_turn(state)

def bj_room_side_bet_result(player_hand, dealer_upcard, side_bets):
    """Settle Perfect Pairs and 21+3 side bets; multipliers include returned stake."""
    pp_bet = int((side_bets or {}).get("pp", 0))
    three_bet = int((side_bets or {}).get("three", 0))
    payout = 0
    results = {}
    if pp_bet:
        a, b = player_hand[0], player_hand[1]
        if a["rank"] == b["rank"]:
            if a["suit"] == b["suit"]:
                label, mult = "Perfect Pair", 30
            elif (a["suit"] in ("♥", "♦")) == (b["suit"] in ("♥", "♦")):
                label, mult = "Colored Pair", 10
            else:
                label, mult = "Mixed Pair", 5
            amount = pp_bet * mult
        else:
            label, mult, amount = "No Pair", 0, 0
        payout += amount
        results["pp"] = {"result": label, "multiplier": mult, "payout": amount}
    if three_bet:
        cards = [player_hand[0], player_hand[1], dealer_upcard]
        ranks = [c["rank"] for c in cards]
        suits = [c["suit"] for c in cards]
        rank_values = sorted(set(14 if r == "A" else {"J":11,"Q":12,"K":13}.get(r, int(r) if r.isdigit() else 0) for r in ranks))
        is_flush = len(set(suits)) == 1
        is_trips = len(set(ranks)) == 1
        is_straight = False
        if len(set(ranks)) == 3:
            vals = sorted(14 if r == "A" else {"J":11,"Q":12,"K":13}.get(r, int(r) if r.isdigit() else 0) for r in ranks)
            is_straight = vals == [2,3,14] or vals[2]-vals[0] == 2
        if is_trips and is_flush:
            label, mult = "Suited Trips", 100
        elif is_straight and is_flush:
            label, mult = "Straight Flush", 40
        elif is_trips:
            label, mult = "Three of a Kind", 30
        elif is_straight:
            label, mult = "Straight", 10
        elif is_flush:
            label, mult = "Flush", 5
        else:
            label, mult = "No Win", 0
        amount = three_bet * mult
        payout += amount
        results["three"] = {"result": label, "multiplier": mult, "payout": amount}
    return payout, results

def bj_room_advance_expired(cursor, state):
    now = datetime.now(timezone.utc).timestamp()
    if state.get("phase") == "betting":
        if not state.get("deadline") or now < float(state["deadline"]):
            return
        participants = [p for p in state["seats"] if int(p.get("bet") or 0) >= 5]
        removed_idle = []
        for player in state["seats"]:
            if int(player.get("bet") or 0) < 5 and not player.get("hands"):
                missed = int(player.get("missed_bet_rounds") or 0) + 1
                player["missed_bet_rounds"] = missed
                if missed >= 2:
                    removed_idle.append(player.get("name", "PLAYER"))
        state["seats"] = [
            p for p in state["seats"]
            if int(p.get("bet") or 0) >= 5 or int(p.get("missed_bet_rounds") or 0) < 2
        ]
        if not participants:
            state["phase"], state["deadline"] = "waiting", None
            state["message"] = (
                "BET未操作が続いたプレイヤーを参加キャンセル・退席させました。ロビーに戻ります。"
                if removed_idle else "BETがなかったためラウンドをキャンセルしました。BETをしない状態が2回続くと自動退席します。"
            )
            return
        # Keep first-time non-bettors seated for one more round; the second
        # consecutive missed BET removes them from the shared table.
        for p in participants:
            currency = p.get("currency", "$")
            score = bj_room_score(cursor, p["user_id"], currency)
            bet = int(p["bet"])
            side_bets = p.get("side_bets", {})
            total_bet = bet + int(side_bets.get("pp", 0)) + int(side_bets.get("three", 0))
            if score < total_bet:
                p["bet"], p["status"] = 0, "insufficient_score"
                continue
            bj_room_set_score(cursor, p["user_id"], score - total_bet, currency)
            p["balance"] = score - total_bet
        participants = [p for p in participants if int(p.get("bet") or 0) >= 5]
        state["seats"] = participants
        if not participants:
            state["phase"], state["deadline"], state["message"] = "waiting", None, "スコア不足のためラウンドを開始できませんでした"
            return
        state["deck"] = web_bj_new_deck()
        state["dealer"] = [web_bj_draw(state["deck"]), web_bj_draw(state["deck"])]
        now = datetime.now(timezone.utc).timestamp()
        for p in participants:
            p["hands"] = [[web_bj_draw(state["deck"]), web_bj_draw(state["deck"])]]
            p["hand_bets"] = [int(p["bet"])]
            side_payout, side_results = bj_room_side_bet_result(p["hands"][0], state["dealer"][0], p.get("side_bets", {}))
            p["side_bet_payout"], p["side_bet_results"] = side_payout, side_results
            p["hand_done"] = [web_bj_value(p["hands"][0]) >= 21]
            p["active_hand"] = 0
            p["status"] = "playing" if not p["hand_done"][0] else "done"
            p.pop("pending_action", None)
            if p["hand_done"][0]:
                p["active_hand"] = 1
        state["phase"], state["turn_index"], state["message"] = "playing", 0, "全プレイヤー同時に操作受付中"
        state["action_round"] = 0
        state["deadline"] = None
        bj_room_finish_turn(state)
        return
    if state.get("phase") == "playing":
        deadline = state.get("deadline")
        if deadline and now >= float(deadline):
            bj_room_process_action_round(cursor, state, timed_out=True)
def bj_room_settle_scores(cursor, state):
    for p in state.get("seats", []):
        uid = str(p["user_id"])
        currency = p.get("currency", "$")
        score = bj_room_score(cursor, uid, currency)
        payout = int(p.get("payout", 0))
        total_bet = sum(int(x) for x in p.get("hand_bets", []) or [p.get("bet", 0)]) + sum(int(x) for x in (p.get("side_bets") or {}).values())
        payout, vip_cashback, is_vip = web_vip_adjust_settlement(uid, total_bet, payout)
        after = score + payout + vip_cashback
        p["payout"], p["vip_cashback"], p["is_vip"] = payout, vip_cashback, is_vip
        bj_room_set_score(cursor, uid, after, currency)
        p["balance"] = after

        # Round-end win log: record only positive net results, once per settled round.
        net_win = payout + vip_cashback - total_bet
        if net_win > 0:
            schedule_web_coin_log(
                {
                    "id": uid,
                    "username": p.get("name") or uid,
                    "currency": currency,
                },
                "BLACKJACK",
                "WIN",
                net_win,
                score,
                after,
                details=f"BET: {total_bet:,} / PAYOUT: {payout:,}",
                payout=payout,
            )

@app.route("/api/blackjack/room/bet", methods=["POST"])
def web_api_blackjack_room_bet():
    user, error = web_bj_room_auth(True)
    if error: return error
    data = request.get_json(silent=True) or {}
    table_id = str(data.get("table_id","standard-1"))
    bet = data.get("bet")
    side_bets = data.get("side_bets") or {}
    pp_bet = side_bets.get("pp", 0) if isinstance(side_bets, dict) else 0
    three_bet = side_bets.get("three", 0) if isinstance(side_bets, dict) else 0
    currency = str(data.get("currency", "$")).strip().upper()
    # Normalize legacy UI labels to the canonical shared-score currency key.
    if currency in ("MTC", "MTC SCORE", "SCORE"):
        currency = "$"
    if currency not in ("$", "OWO"):
        return jsonify({"error":"invalid_currency","message":"通貨を選択し直してね。"}),400
    if table_id not in BJ_TABLE_LIMITS: return jsonify({"error":"invalid_table"}),400
    if isinstance(bet,bool) or not isinstance(bet,int) or bet < 5 or bet > BJ_TABLE_LIMITS[table_id]:
        return jsonify({"error":"invalid_bet","message":f'BETは5〜{BJ_TABLE_LIMITS[table_id]:,}スコアだよ。'}),400
    if any(isinstance(v,bool) or not isinstance(v,int) or v < 0 or v > BJ_TABLE_LIMITS[table_id] for v in (pp_bet, three_bet)):
        return jsonify({"error":"invalid_side_bet","message":"PP / 21+3 のBET額が不正です。"}),400
    uid = str(user["id"])
    if table_id.startswith("high-"):
        try:
            if not web_member_has_blackjack_vip(uid): return jsonify({"error":"vip_required","message":"HIGH TABLEはVIP限定です。"}),403
        except Exception:
            app.logger.exception("BJ VIP validation failed")
            return jsonify({"error":"vip_check_unavailable"}),503
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state = bj_room_ensure(cursor,table_id)
                bj_room_advance_expired(cursor,state)
                if state.get("phase") not in ("waiting","betting"):
                    return jsonify({"error":"round_active","message":"現在のラウンド終了後に参加できます。"}),409
                p = next((x for x in state["seats"] if x["user_id"]==uid),None)
                if not p:
                    if len(state["seats"]) >= BJ_ROOM_MAX_PLAYERS:
                        return jsonify({"error":"table_full","message":"このテーブルは満席です。"}),409
                    p = {"user_id":uid,"name":str(user.get("global_name") or user.get("username") or "PLAYER")[:32],
                         "status":"seated","bet":0,"hands":[],"hand_bets":[],"hand_done":[],
                         "active_hand":0,"joined_at":datetime.now(timezone.utc).timestamp()}
                    state["seats"].append(p)
                if state["phase"] == "waiting":
                    state["phase"]="betting"
                    state["message"]="BET受付中"
                    wait_seconds = BJ_SOLO_BET_WINDOW_SECONDS if len(state["seats"]) == 1 else BJ_BET_WINDOW_SECONDS
                    state["deadline"]=(datetime.now(timezone.utc)+timedelta(seconds=wait_seconds)).timestamp()
                # Lock each player's bet after their first BET/DEAL submission.
                if int(p.get("bet") or 0) >= 5:
                    return jsonify({"error":"bet_locked","message":"BET送信済みのため、このラウンド中はBETを変更できません。"}),409
                total_initial_bet = bet + pp_bet + three_bet
                bal = bj_room_score(cursor,uid,currency)
                if bal < total_initial_bet: return jsonify({"error":"insufficient_score","message":("OWOスコア" if currency=="OWO" else "スコア")+"が足りないよ。"}),400
                p["bet"]=bet
                p["missed_bet_rounds"]=0
                p["last_activity_at"]=datetime.now(timezone.utc).timestamp()
                p["side_bets"]={"pp":pp_bet,"three":three_bet}
                p["side_bet_payout"]=0
                p["side_bet_results"]={}
                p["currency"]=currency
                p["name"]=str(user.get("global_name") or user.get("username") or p.get("name") or "PLAYER")[:32]
                p["balance"]=bal
                # A solo player pressing DEAL NOW starts immediately; otherwise the solo lobby
                # keeps a 10-second countdown for another participant to join.
                if len(state.get("seats", [])) == 1:
                    state["deadline"] = datetime.now(timezone.utc).timestamp()
                    bj_room_advance_expired(cursor, state)
                    if state.get("phase") == "finished" and not state.get("settled"):
                        bj_room_settle_scores(cursor, state)
                        state["settled"] = True
                web_bj_room_save(cursor,table_id,state)
        return jsonify(bj_room_public(state,uid))
    except Exception:
        app.logger.exception("BJ room bet failed")
        return jsonify({"error":"room_bet_failed"}),503

@app.route("/api/blackjack/room/action", methods=["POST"])
def web_api_blackjack_room_action():
    user, error = web_bj_room_auth(True)
    if error: return error
    data=request.get_json(silent=True) or {}
    table_id=str(data.get("table_id","standard-1"))
    action=str(data.get("action","")).upper()
    if table_id not in BJ_TABLE_LIMITS or action not in ("HIT","STAND","DOUBLE","SPLIT"):
        return jsonify({"error":"invalid_action"}),400
    uid=str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state=bj_room_ensure(cursor,table_id)
                bj_room_evict_idle_players(state)
                now=datetime.now(timezone.utc).timestamp()
                if state.get("phase")=="playing" and state.get("deadline") and now >= float(state["deadline"]):
                    bj_room_advance_expired(cursor,state)
                    if state.get("phase")=="finished" and not state.get("settled"):
                        bj_room_settle_scores(cursor,state)
                        state["settled"]=True
                    web_bj_room_save(cursor,table_id,state)
                    return jsonify({"error":"turn_expired","message":"15秒の全員共通の選択時間が終了しました。"}),409
                if state.get("phase")!="playing":
                    return jsonify({"error":"no_turn","message":"現在操作できるラウンドではありません。"}),409
                p=next((x for x in state["seats"] if x.get("user_id")==uid),None)
                if not p or p.get("status")!="playing":
                    return jsonify({"error":"hand_complete","message":"あなたの手札は終了しています。"}),409
                if p.get("pending_action"):
                    return jsonify({"error":"already_submitted","message":"この選択ラウンドでは送信済みです。"}),409
                active_hand = p["hands"][p["active_hand"]]
                if action == "DOUBLE" and len(active_hand) != 2:
                    return jsonify({"error":"action_unavailable","message":"DOUBLEは最初の2枚だけ使えるよ。"}),400
                if action == "SPLIT" and (len(active_hand) != 2 or active_hand[0]["rank"] != active_hand[1]["rank"] or len(p["hands"]) != 1):
                    return jsonify({"error":"action_unavailable","message":"同じ数字の2枚のときだけSPLITできるよ。"}),400
                if action in ("DOUBLE","SPLIT"):
                    currency=p.get("currency", "$")
                    bal=bj_room_score(cursor,uid,currency)
                    extra=int(p["hand_bets"][p["active_hand"]])
                    if bal<extra: return jsonify({"error":"insufficient_score","message":"追加スコアが足りないよ。"}),400
                    bj_room_set_score(cursor,uid,bal-extra,currency)
                    p["_balance_for_action"]=bal-extra
                    p["balance"]=bal-extra
                p["pending_action"]=action
                active_players=[x for x in state["seats"] if x.get("status")=="playing"]
                if active_players and all(x.get("pending_action") for x in active_players):
                    bj_room_process_action_round(cursor,state)
                if state.get("phase")=="finished" and not state.get("settled"):
                    bj_room_settle_scores(cursor,state)
                    state["settled"]=True
                web_bj_room_save(cursor,table_id,state)
        return jsonify(bj_room_public(state,uid))
    except Exception:
        app.logger.exception("BJ room action failed")
        return jsonify({"error":"room_action_failed"}),503

@app.route("/api/blackjack/room/state")
def web_api_blackjack_room_state():
    user,error=web_bj_room_auth()
    if error: return error
    table_id=str(request.args.get("table_id","standard-1"))
    if table_id not in BJ_TABLE_LIMITS: return jsonify({"error":"invalid_table"}),400
    uid=str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                state=bj_room_ensure(cursor,table_id)
                bj_room_advance_expired(cursor,state)
                if state.get("phase")=="finished" and state.get("deadline") is not None:
                    state["deadline"]=None
                # When a deadline auto-play completes a round, settle every player's score.
                if state.get("phase")=="finished" and not state.get("settled"):
                    bj_room_settle_scores(cursor,state)
                    state["settled"]=True
                web_bj_room_save(cursor,table_id,state)
        return jsonify(bj_room_public(state,uid))
    except Exception:
        app.logger.exception("BJ room state failed")
        return jsonify({"error":"room_state_failed"}),503

@app.route("/api/blackjack/tables/status")
def web_api_blackjack_tables_status():
    user,error=web_bj_room_auth()
    if error:
        return error
    try:
        tables=[]
        with connect() as connection:
            with connection.cursor() as cursor:
                for table_id in BJ_TABLE_LIMITS:
                    state=bj_room_ensure(cursor,table_id)
                    bj_room_evict_idle_players(state)
                    bj_room_advance_expired(cursor,state)
                    if state.get("phase")=="finished" and not state.get("settled"):
                        bj_room_settle_scores(cursor,state)
                        state["settled"]=True
                    if state.get("phase")=="finished":
                        state["deadline"]=None
                    web_bj_room_save(cursor,table_id,state)
                    tables.append({
                        "table_id":table_id,
                        "players":len(state.get("seats",[])),
                        "limit":BJ_ROOM_MAX_PLAYERS,
                        "queue":len(state.get("queue",[])),
                        "phase":state.get("phase","waiting"),
                    })
        return jsonify({"ok":True,"tables":tables})
    except Exception:
        app.logger.exception("BJ table status failed")
        return jsonify({"error":"table_status_failed"}),503

@app.route("/blackjack/tables")
def web_blackjack_tables_page():
    return send_from_directory(str(WEB_DIR), "blackjack_tables.html")


@app.route("/blackjack")
def web_blackjack_page():
    return send_from_directory(str(WEB_DIR), "blackjack.html")


@app.route("/blackjack/3d")
def web_blackjack_3d_page():
    return send_from_directory(str(WEB_DIR), "blackjack_3d_table.html", max_age=0)

@app.route("/blackjack-assets/<path:filename>")
def web_blackjack_asset(filename):
    # Serve artwork stored in the web directory for the 3D blackjack scene.
    return send_from_directory(str(WEB_DIR), filename, conditional=True, max_age=3600)


@app.route("/poker")
@app.route("/poker.html")
def web_poker_page():
    return send_from_directory(str(WEB_DIR), "poker.html")


@app.route("/videoslot")
def web_videoslot_page():
    return send_from_directory(str(WEB_DIR), "videoslot.html")


@app.route("/cheeseslot")
@app.route("/cheeseslot.html")
def web_cheeseslot_page():
    response = send_from_directory(str(WEB_DIR), "cheeseslot.html", max_age=0, conditional=False)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@app.route("/api/videoslot/assets/<asset_key>")
def web_videoslot_asset_from_neon(asset_key):
    # 公開URLは.png、Tursoの既存保存キーは.webpのまま参照する。
    storage_key = VIDEOSLOT_ASSET_ALIASES.get(asset_key, asset_key)
    if (asset_key not in VIDEOSLOT_ASSET_KEYS and asset_key not in VIDEOSLOT_ASSET_ALIASES) or not TURSO_DATABASE_URL:
        return jsonify({"error": "asset_not_found"}), 404
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT content_type, asset_data FROM web_videoslot_assets WHERE asset_key=?",
                    (storage_key,)
                )
                row = cursor.fetchone()
        if not row:
            return jsonify({"error": "asset_not_found", "asset": storage_key}), 404
        asset_data = bytes(row[1])
        content_type = row[0]
        # 実データの形式を最終判定し、拡張子や古いDBのMIME値に依存しない。
        if asset_key != "scene_background.mp4":
            if asset_data.startswith(b"\x89PNG\r\n\x1a\n"):
                content_type = "image/png"
            elif asset_data.startswith(b"RIFF") and asset_data[8:12] == b"WEBP":
                content_type = "image/webp"
            elif asset_data.startswith(b"\xff\xd8\xff"):
                content_type = "image/jpeg"
            elif asset_data.startswith((b"GIF87a", b"GIF89a")):
                content_type = "image/gif"
        if asset_key == "scene_background.mp4":
            return send_file(BytesIO(asset_data), mimetype=content_type, conditional=True, max_age=3600, download_name=asset_key)
        response = Response(asset_data, mimetype=content_type)
        response.headers["Cache-Control"] = "public, max-age=3600"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response
    except Exception as error:
        print(f"[VIDEOSLOT ASSET READ ERROR] {asset_key}: {error}")
        return jsonify({"error": "asset_unavailable"}), 503


@app.route("/669BCB45-CA31-4F1A-8670-5C7791F59B33.png")
@app.route("/slot_symbols.webp")
@app.route("/rare_chigyu.webp")
@app.route("/chigyu.webp")
@app.route("/IMG_1808.jpeg")
@app.route("/IMG_1809.jpeg")
@app.route("/IMG_1810.jpeg")
@app.route("/IMG_1811.jpeg")
@app.route("/IMG_1812.jpeg")
@app.route("/cheese_god.png")
@app.route("/IMG_1813.jpeg")
@app.route("/IMG_1814.png")
@app.route("/IMG_1815.webp")
@app.route("/image.jpeg")
@app.route("/symbol_7_red_topping.png")
@app.route("/symbol_8_eggs.png")
@app.route("/symbol_2_cheese.png")
@app.route("/symbol_1_cow.png")
@app.route("/symbol_4_glasses_woman.png")
@app.route("/symbol_5_glasses_man.png")
@app.route("/symbol_3_cheese_bowl.png")
@app.route("/IMG_2270.jpeg")
@app.route("/IMG_2272.jpeg")
@app.route("/IMG_2273.jpeg")
@app.route("/IMG_2274.jpeg")
@app.route("/IMG_2275.jpeg")
@app.route("/IMG_2278.jpeg")
@app.route("/6DC122D4-AE48-42E8-87FB-F4EDCFF936F4.png")
@app.route("/6D02533F-BA10-4FE1-BBA5-26CC4D0ACE51.png")
@app.route("/A2C59185-A679-40CA-BADA-8047D19D038B.jpeg")
@app.route("/C40BAA47-9665-4588-A85C-9BB7B5D929E9.png")
def web_videoslot_asset():
    from flask import request
    return send_from_directory(str(WEB_DIR), request.path.lstrip("/"))


@app.route("/game-icon/<path:filename>")
def web_game_icon_asset(filename):
    # Lobby artwork stored directly in web/ rather than assets/game-icons/.
    root_assets = {
        "mine.png": "E3F384D6-BAAA-409C-8BEC-2B9B79F2E90A.png",
        "highlow.png": "8B872E80-9F92-407F-9863-DE3EF3205BF4.png",
        "poker.png": "5B00538E-AA3A-4952-A12D-352220DFC090.png",
        "cheegyu_slot.png": "032DD452-ABE7-4126-95D4-58E34C7E8EEA.png",
        "roulette.png": "C91F0459-AE1C-4C40-A0B7-13385CA81B87.png",
        "plinko.png": "56F4B7A0-D49E-4AAB-97AC-0D1251BBF4B3.png",
        "blackjack.png": "7BF25C7C-418D-4F54-AEFC-9B3F4BA58890.png",
        "treasure_hunter.png": "D763A5A6-4E04-484E-94BE-353F4B92CEC6.png",
        "excavation_slot.png": "C5D84440-49D3-4861-A743-9166606FF679.png",
        "coin_flip.png": "CE9C9A5B-1703-4F07-A1C9-38B8568534BB.png",
        "chicken_road.png": "4F0100EA-1040-4D0F-836D-BF9BA47AECB9.png",
        "chicken_classic_road.png": "CCBD4B37-1B30-4507-B8BB-A179B801A8C4.png",
        "crash.png": "36B129DE-89C4-40B7-A23E-49A913450940.png",
    }
    if filename in root_assets:
        return send_from_directory(str(WEB_DIR), root_assets[filename])
    return send_from_directory(str(WEB_DIR / "assets" / "game-icons"), filename)


@app.route("/game_icons.js")
def web_game_icons_script():
    return send_from_directory(str(WEB_DIR), "game_icons.js", mimetype="application/javascript")


def excavation_read_score(cursor, user_id, currency, lock=False):
    if currency == "OWO":
        cursor.execute(
            "INSERT INTO web_owo_balances(user_id,balance) VALUES(?,0) ON CONFLICT(user_id) DO NOTHING",
            (user_id,))
        cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?",
                       (user_id,))
        row = cursor.fetchone()
        return int(row[0] or 0)
    cursor.execute(
        "INSERT INTO bot_json_data(data_key,payload) VALUES(?,'{}') ON CONFLICT(data_key) DO NOTHING",
        (SCORE_DATA_KEY,))
    cursor.execute(
        "SELECT COALESCE(json_extract(payload, '$.' || json_quote(?)), 0) FROM bot_json_data WHERE data_key=?",
        (user_id, SCORE_DATA_KEY))
    return int(cursor.fetchone()[0] or 0)

def excavation_write_score(cursor, user_id, currency, score):
    if currency == "OWO":
        cursor.execute("UPDATE web_owo_balances SET balance=? WHERE user_id=?",
                       (int(score), user_id))
    else:
        cursor.execute("""
            UPDATE bot_json_data
            SET payload=json_set(COALESCE(payload,'{}'),
                '$."' || ? || '"',?)            WHERE data_key=?
        """, (user_id, int(score), SCORE_DATA_KEY))



# ==================================================
# DAILY REWARDS — 16–26 December 2026
# These routes live in main.py because Railway starts web_only.py,
# which imports the Flask app from this module.
# ==================================================
REWARD_START = datetime(2026, 12, 16, tzinfo=timezone(timedelta(hours=9))).date()
REWARD_END = datetime(2026, 12, 26, tzinfo=timezone(timedelta(hours=9))).date()
REWARD_DAYS = {
    16: {"score": 10000, "label": "10,000 OWO"},
    17: {"score": 20000, "label": "20,000 OWO"},
    18: {"chest": "wooden", "label": "木の宝箱"},
    19: {"score": 30000, "label": "30,000 OWO"},
    20: {"chest": "silver", "label": "銀の宝箱"},
    21: {"score": 50000, "label": "50,000 OWO"},
    22: {"chest": "gold", "label": "金の宝箱"},
    23: {"score": 100000, "label": "100,000 OWO"},
    24: {"chest": "diamond", "label": "ダイヤ宝箱"},
    25: {"chest": "royal", "label": "ロイヤル宝箱"},
    26: {"score": 5000000, "chest": "legendary", "label": "5,000,000 OWO + 伝説の宝箱"},
}
CHEST_PAYOUTS = {
    "wooden": (5000, 25000),
    "silver": (20000, 75000),
    "gold": (50000, 200000),
    "diamond": (100000, 500000),
    "royal": (250000, 1000000),
    "legendary": (1000000, 5000000),
}

def rewards_ensure_tables(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_daily_reward_claims (
            user_id TEXT NOT NULL,
            reward_date DATE NOT NULL,
            score_amount BIGINT NOT NULL DEFAULT 0,
            chest_type TEXT,
            claimed_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(user_id, reward_date)
        )
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_reward_chests (
            chest_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            chest_type TEXT NOT NULL,
            claimed_date DATE NOT NULL,
            opened_at TEXT,
            payout BIGINT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    cursor.execute("""
        CREATE INDEX IF NOT EXISTS idx_web_reward_chests_user_unopened
        ON web_reward_chests(user_id, chest_type) WHERE opened_at IS NULL
    """)

def rewards_today():
    return datetime.now(timezone(timedelta(hours=9))).date()

def rewards_user_id():
    user = session.get("user")
    return str(user.get("id")) if isinstance(user, dict) and user.get("id") else None

@app.get("/api/rewards/state")
def api_rewards_state():
    user_id = rewards_user_id()
    if not user_id:
        return jsonify({"error": "login_required", "message": "Discordでログインしてください。"}), 401
    today = rewards_today()
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                score = excavation_read_score(cursor, user_id, "OWO")
                cursor.execute("SELECT reward_date FROM web_daily_reward_claims WHERE user_id=?", (user_id,))
                claimed = {to_isoformat(row[0]) for row in cursor.fetchall()}
                cursor.execute("""
                    SELECT chest_type, COUNT(*) FROM web_reward_chests
                    WHERE user_id=? AND opened_at IS NULL GROUP BY chest_type
                """, (user_id,))
                chest_counts = {row[0]: int(row[1]) for row in cursor.fetchall()}
            connection.commit()
        days = []
        for day, reward in REWARD_DAYS.items():
            reward_date = datetime(2026, 12, day).date()
            days.append({
                "day": day, "date": reward_date.isoformat(),
                "label": reward["label"], "chest": bool(reward.get("chest")),
                "claimed": reward_date.isoformat() in claimed
            })
        chests = [{"type": kind, "count": count} for kind, count in chest_counts.items() if count]
        return jsonify({
            "today": today.isoformat(), "balance": score, "days": days, "chests": chests,
            "today_available": REWARD_START <= today <= REWARD_END,
            "today_claimed": today.isoformat() in claimed
        })
    except Exception:
        app.logger.exception("Daily rewards state failed")
        return jsonify({"error": "rewards_unavailable", "message": "ログインボーナスを取得できませんでした。"}), 503

@app.post("/api/rewards/claim")
def api_rewards_claim():
    user_id = rewards_user_id()
    if not user_id:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordでログインしてください。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    today = rewards_today()
    if not REWARD_START <= today <= REWARD_END:
        return jsonify({"ok": False, "error": "outside_event", "message": "ログインボーナスの開催期間外です。"}), 400
    reward = REWARD_DAYS[today.day]
    score = int(reward.get("score", 0))
    chest = reward.get("chest")
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                cursor.execute("SELECT ?", (user_id + ":daily-reward",))
                cursor.execute(
                    "SELECT 1 FROM web_daily_reward_claims WHERE user_id=? AND reward_date=?",
                    (user_id, today)
                )
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"ok": False, "error": "already_claimed", "message": "今日は受取済みです。"}), 409
                score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                if score:
                    score += score
                    excavation_write_score(cursor, user_id, "OWO", score)
                if chest:
                    cursor.execute(
                        "INSERT INTO web_reward_chests(user_id,chest_type,claimed_date) VALUES(?,?,?)",
                        (user_id, chest, today)
                    )
                cursor.execute("""
                    INSERT INTO web_daily_reward_claims(user_id,reward_date,score_amount,chest_type)
                    VALUES(?,?,?,?)
                """, (user_id, today, score, chest))
            connection.commit()
        message = f"{score:,} OWOを受け取りました。" if score else "宝箱を獲得しました。"
        if chest:
            message += f" {chest} chestも追加！"
        return jsonify({"ok": True, "score": score, "chest": chest, "balance": score, "message": message})
    except Exception:
        app.logger.exception("Daily rewards claim failed")
        return jsonify({"ok": False, "error": "claim_failed", "message": "受取処理に失敗しました。"}), 503

@app.post("/api/rewards/open-chest")
def api_rewards_open_chest():
    user_id = rewards_user_id()
    if not user_id:
        return jsonify({"ok": False, "error": "login_required", "message": "Discordでログインしてください。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてください。"}), 403
    data = request.get_json(silent=True) or {}
    chest_type = str(data.get("type") or "")
    if chest_type not in CHEST_PAYOUTS:
        return jsonify({"ok": False, "error": "invalid_chest", "message": "宝箱の種類が不正です。"}), 400
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                rewards_ensure_tables(cursor)
                cursor.execute("SELECT ?", (user_id + ":daily-reward",))
                cursor.execute("""
                    SELECT chest_id FROM web_reward_chests
                    WHERE user_id=? AND chest_type=? AND opened_at IS NULL
                    ORDER BY chest_id LIMIT 1
                """, (user_id, chest_type))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_chest", "message": "その宝箱を持っていません。"}), 404
                low, high = CHEST_PAYOUTS[chest_type]
                payout = low + secrets.randbelow(high - low + 1)
                score = excavation_read_score(cursor, user_id, "OWO", lock=True) + payout
                excavation_write_score(cursor, user_id, "OWO", score)
                cursor.execute(
                    "UPDATE web_reward_chests SET opened_at=CURRENT_TIMESTAMP,payout=? WHERE chest_id=?",
                    (payout, int(row[0]))
                )
            connection.commit()
        return jsonify({"ok": True, "payout": payout, "balance": score})
    except Exception:
        app.logger.exception("Daily reward chest opening failed")
        return jsonify({"ok": False, "error": "open_failed", "message": "宝箱を開けられませんでした。"}), 503


@app.post("/api/royal-jewel-blast/spin")
def api_royal_jewel_blast_spin():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied_token or not secrets.compare_digest(token, supplied_token):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    bet = data.get("bet", 250)
    if isinstance(bet, bool) or not isinstance(bet, int) or bet < 50 or bet > 100000 or bet % 50 != 0:
        return jsonify({"ok": False, "error": "invalid_bet"}), 400
    user_id = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT ?", (user_id,))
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
                    app.logger.error("Royal Jewel Blast debit mismatch user=%s", user_id)
                    return jsonify({"ok": False, "error": "debit_failed"}), 503
            connection.commit()
        return jsonify({"ok": True, "bet": bet, "currency": "OWO",
                        "balance": verified_score})
    except Exception:
        app.logger.exception("Royal Jewel Blast spin debit failed")
        return jsonify({"ok": False, "error": "spin_debit_failed"}), 503


@app.post("/api/royal-jewel-blast/settle")
def api_royal_jewel_blast_settle():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied_token or not secrets.compare_digest(token, supplied_token):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    try:
        data = request.get_json(silent=True) or {}
        payout = int(data.get("payout", 0))
        if payout < 0 or payout > 100000000:
            return jsonify({"ok": False, "error": "invalid_payout"}), 400
        user_id = str(user["id"])
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT ?", (user_id,))
                score = excavation_read_score(cursor, user_id, "OWO", lock=True)
                new_score = score + payout
                if payout:
                    excavation_write_score(cursor, user_id, "OWO", new_score)
                    verified = excavation_read_score(cursor, user_id, "OWO", lock=True)
                    if verified != new_score:
                        connection.rollback()
                        return jsonify({"ok": False, "error": "settlement_failed"}), 503
            connection.commit()
        return jsonify({"ok": True, "payout": payout, "balance": new_score, "currency": "OWO"})
    except Exception:
        app.logger.exception("Royal Jewel Blast payout settlement failed")
        return jsonify({"ok": False, "error": "settlement_failed"}), 503

@app.post("/api/royal-jewel-blast/log-win")
def api_royal_jewel_blast_log_win():
    user = session.get("user")
    if not user:
        return jsonify({"ok": False, "error": "login_required"}), 401
    token = session.get("web_csrf_token")
    supplied_token = request.headers.get("X-CSRF-Token", "")
    if not token or not supplied_token or not secrets.compare_digest(token, supplied_token):
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    try:
        data = request.get_json(silent=True) or {}
        bet = data.get("bet", 0)
        payout = data.get("payout", 0)
        if (isinstance(bet, bool) or not isinstance(bet, int) or
                isinstance(payout, bool) or not isinstance(payout, int) or
                bet <= 0 or payout <= bet or payout > 100000000):
            return jsonify({"ok": True, "logged": False})
        # 純増1 OWO以上の勝利を、共通WIN FEEDとDiscord勝利ログの両方へ送る。
        # schedule_web_coin_log内でOWOの純増を判定し、通常勝利はCasino Win Log、
        # 大当たりはCasino Win LogとBig Win Logへ送信する。
        net_profit = payout - bet
        schedule_web_coin_log(
            user,
            "ROYAL JEWEL BLAST",
            "WIN",
            net_profit,
            0,
            net_profit,
            details=f"BET: {bet:,} OWO | PAYOUT: {payout:,} OWO",
        )
        return jsonify({"ok": True, "logged": True, "queued": True, "net_profit": net_profit})
    except Exception:
        app.logger.exception("Royal Jewel Blast win feed logging failed")
        return jsonify({"ok": False, "error": "win_log_failed"}), 503


def record_web_game_activity(cursor, user, game, currency, bet, win_amount, net_result):
    # WIN FEEDはOWOかつ純増1以上の結果だけを保存する。
    if str(currency or "").upper() != "OWO" or int(net_result or 0) <= 0:
        return
    cursor.execute("CREATE TABLE IF NOT EXISTS web_game_activity (activity_id INTEGER PRIMARY KEY AUTOINCREMENT,user_id TEXT NOT NULL,display_name TEXT NOT NULL,game_name TEXT NOT NULL,currency TEXT NOT NULL,bet BIGINT NOT NULL DEFAULT 0,win_amount BIGINT NOT NULL DEFAULT 0,net_result BIGINT NOT NULL DEFAULT 0,created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)")
    cursor.execute("INSERT INTO web_game_activity (user_id,display_name,game_name,currency,bet,win_amount,net_result) VALUES (?,?,?,?,?,?,?)", (str(user.get('id') or ''),str(user.get('display_name') or user.get('username') or 'Player')[:80],game,currency,max(0,int(bet)),max(0,int(win_amount)),int(net_result)))


# ==================================================
# CRASH GAME — routes registered on Railway's live Flask app (main.py)
# ==================================================
def crash_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_crash_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            bet BIGINT NOT NULL,
            crash_multiplier NUMERIC(10,2) NOT NULL,
            crash_after_seconds NUMERIC(12,5) NOT NULL,
            started_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%d %H:%M:%f', 'now')),
            finished BOOLEAN NOT NULL DEFAULT FALSE,
            cashed_out BOOLEAN NOT NULL DEFAULT FALSE,
            payout BIGINT NOT NULL DEFAULT 0
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS web_crash_active_idx ON web_crash_rounds(user_id) WHERE finished=FALSE")

def crash_currency(data):
    currency = data.get("currency", "OWO")
    return currency if currency in ("MTC", "OWO") else None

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
        with connect() as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT ?", (str(user["id"]),))
                score = excavation_read_score(cursor, str(user["id"]), currency)
                cursor.execute("""
                    SELECT round_id, bet, currency, crash_after_seconds,
                           (julianday('now') - julianday(started_at)) * 86400.0, cashed_out, payout
                    FROM web_crash_rounds
                    WHERE user_id=? AND finished=FALSE
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]),))
                row = cursor.fetchone()
                active = None
                if row:
                    rid, bet, round_currency, crash_after, elapsed, cashed, payout = row
                    elapsed = float(elapsed or 0)
                    crash_after = float(crash_after)
                    if elapsed >= crash_after:
                        cursor.execute("UPDATE web_crash_rounds SET finished=TRUE WHERE round_id=?", (rid,))
                        if not cashed:
                            record_web_game_activity(cursor, user, "CRASH", round_currency, bet, 0, -bet)
                    else:
                        active = {
                            "round_id": int(rid), "bet": int(bet), "currency": round_currency,
                            "elapsed": elapsed, "multiplier": round(float(crash_multiplier_at(elapsed)), 2),
                            "cashed_out": bool(cashed), "payout": int(payout or 0)
                        }
            connection.commit()
        return jsonify({"ok": True, "balance": score, "currency": currency, "active": active})
    except Exception:
        app.logger.exception("Crash state failed")
        return jsonify({"error": "state_unavailable"}), 503

@app.post("/api/crash/start")
def api_crash_start():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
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
        with connect() as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT ?", (str(user["id"]),))
                cursor.execute("SELECT round_id FROM web_crash_rounds WHERE user_id=? AND finished=FALSE LIMIT 1", (str(user["id"]),))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error": "active_round", "message": "進行中のラウンドがあるよ。"}), 409
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "balance": score,
                                    "message": "選択中のスコア残高が足りないよ。"}), 400
                excavation_write_score(cursor, str(user["id"]), currency, score - bet)
                crash_mult = 1.00 if secrets.randbelow(1000) < 30 else min(
                    120.0, max(1.01, .97 / max(.0001, 1 - secrets.randbelow(999900) / 1000000)))
                crash_mult = math.floor(crash_mult * 100) / 100
                crash_after = crash_seconds_for_multiplier(crash_mult)
                cursor.execute("""
                    INSERT INTO web_crash_rounds
                    (user_id,currency,bet,crash_multiplier,crash_after_seconds)
                    VALUES(?,?,?,?,?) RETURNING round_id
                """, (str(user["id"]), currency, bet, crash_mult, crash_after))
                round_id = int(cursor.fetchone()[0])
            connection.commit()
        return jsonify({"ok": True, "round_id": round_id, "balance": score - bet,
                        "bet": bet, "currency": currency})
    except Exception:
        app.logger.exception("Crash start failed")
        return jsonify({"error": "start_failed"}), 503

@app.post("/api/crash/cashout")
def api_crash_cashout():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                crash_ensure_table(cursor)
                cursor.execute("SELECT ?", (str(user["id"]),))
                cursor.execute("""
                    SELECT round_id, bet, currency, crash_after_seconds,
                           (julianday('now') - julianday(started_at)) * 86400.0
                    FROM web_crash_rounds
                    WHERE user_id=? AND finished=FALSE
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]),))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error": "no_round", "message": "利確できるラウンドがないよ。"}), 409
                rid, bet, currency, crash_after, elapsed = row
                if float(elapsed or 0) >= float(crash_after):
                    cursor.execute("UPDATE web_crash_rounds SET finished=TRUE WHERE round_id=?", (rid,))
                    record_web_game_activity(cursor, user, "CRASH", currency, bet, 0, -bet)
                    connection.commit()
                    score = excavation_read_score(cursor, str(user["id"]), currency)
                    return jsonify({"error": "crashed", "balance": score}), 409
                multiplier = round(crash_multiplier_at(float(elapsed or 0)), 2)
                payout = int(int(bet) * multiplier)
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                cursor.execute("""
                    UPDATE web_crash_rounds SET finished=TRUE, cashed_out=TRUE, payout=?
                    WHERE round_id=?
                """, (payout, rid))
                record_web_game_activity(cursor, user, "CRASH", currency, bet, payout, payout - int(bet))
            connection.commit()
        return jsonify({"ok": True, "balance": score + payout, "payout": payout,
                        "multiplier": multiplier, "currency": currency})
    except Exception:
        app.logger.exception("Crash cashout failed")
        return jsonify({"error": "cashout_failed"}), 503

@app.get("/chicken")
@app.get("/chicken.html")
def chicken_page():
    # Keep the original MR Chicken Road game UI and gameplay.
    response = send_from_directory(str(WEB_DIR / "chicken-classic-road"), "index.html", max_age=0)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    return response


@app.get("/mine")
@app.get("/mine.html")
def mine_page():
    return send_from_directory(str(WEB_DIR), "mine.html")


def mine_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_mine_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL,
            board_size INTEGER NOT NULL,
            bomb_count INTEGER NOT NULL,
            bet BIGINT NOT NULL,
            bomb_positions TEXT NOT NULL,
            revealed_positions TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'active',
            payout BIGINT NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
    """)
    cursor.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS web_mine_one_active_round
        ON web_mine_rounds(user_id, currency) WHERE status='active'
    """)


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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                score = excavation_read_score(cursor, str(user["id"]), currency)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                    FROM web_mine_rounds WHERE user_id=? AND currency=? AND status='active'
                    ORDER BY round_id DESC LIMIT 1
                """, (str(user["id"]), currency))
                game = mine_round_payload(cursor.fetchone())
            connection.commit()
        return jsonify({"balance": score, "currency": currency, "game": game})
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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                score = excavation_read_score(cursor, user_id, currency, lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りません。"}), 400
                excavation_write_score(cursor, user_id, currency, score - bet)
                cursor.execute("""
                    INSERT INTO web_mine_rounds(user_id,currency,board_size,bomb_count,bet,bomb_positions)
                    VALUES(?,?,?,?,?,?)
                    RETURNING round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                """, (user_id, currency, size, bombs, bet, json.dumps(bomb_positions)))
                game = mine_round_payload(cursor.fetchone())
                score -= bet
            connection.commit()
        return jsonify({"ok": True, "balance": score, "game": game})
    except sqlite3.IntegrityError:
        app.logger.info("Mine start blocked by active round")
        return jsonify({"error": "active_round", "message": "進行中のMINEゲームがあります。続きからプレイしてね。"}), 409
    except Exception:
        app.logger.exception("Mine start failed")
        return jsonify({"error": "start_failed", "message": "開始に失敗しました。残高を確認してね。"}), 503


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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout
                    FROM web_mine_rounds WHERE round_id=? AND user_id=?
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
                cursor.execute("SELECT currency FROM web_mine_rounds WHERE round_id=?", (round_id,))
                currency = cursor.fetchone()[0]
                score = excavation_read_score(cursor, str(user["id"]), currency, lock=True)
                if index in bombs:
                    cursor.execute("UPDATE web_mine_rounds SET status='lost',finished_at=CURRENT_TIMESTAMP WHERE round_id=?", (round_id,))
                    record_web_game_activity(cursor, user, "MINE", currency, game["bet"], 0, -game["bet"])
                    game["status"] = "lost"
                    game["bombs"] = bombs
                    bomb = True
                else:
                    revealed.append(index)
                    status = "won" if len(revealed) == game["size"] ** 2 - game["bomb_count"] else "active"
                    cursor.execute("""
                        UPDATE web_mine_rounds SET revealed_positions=?,status=?,
                            finished_at=CASE WHEN ?='won' THEN CURRENT_TIMESTAMP ELSE NULL END
                        WHERE round_id=?
                    """, (json.dumps(revealed), status, status, round_id))
                    game["revealed"] = revealed
                    game["status"] = status
                    bomb = False
                    if status == "won":
                        probability = 1.0
                        total = game["size"] ** 2
                        for step in range(len(revealed)):
                            probability *= (total-game["bomb_count"]-step)/(total-step)
                        payout = int(game["bet"] * 0.97 / probability)
                        excavation_write_score(cursor, str(user["id"]), currency, score + payout)
                        score += payout
                        cursor.execute("UPDATE web_mine_rounds SET payout=? WHERE round_id=?", (payout, round_id))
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
        if game.get("status") == "won":
            mine_net = int(game.get("payout", 0)) - int(game.get("bet", 0))
            schedule_web_coin_log(
                {"id": user.get("id"), "display_name": user.get("display_name") or user.get("username") or "Player", "currency": currency},
                "MINE", "WIN", mine_net, int(score) - int(game.get("payout", 0)), int(score),
                f"BET: {int(game.get('bet', 0)):,} / 盤面: {game.get('size')}×{game.get('size')} / 爆弾: {game.get('bomb_count')} / 安全マス全開放",
                int(game.get("payout", 0)),
            )
        return jsonify({"ok": True, "balance": score, "game": game, "bomb": bomb})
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
        with connect() as connection:
            with connection.cursor() as cursor:
                mine_ensure_table(cursor)
                cursor.execute("""
                    SELECT round_id,board_size,bomb_count,bet,bomb_positions,revealed_positions,status,payout,currency
                    FROM web_mine_rounds WHERE round_id=? AND user_id=?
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
                cursor.execute("UPDATE web_mine_rounds SET status='cashed_out',payout=?,finished_at=CURRENT_TIMESTAMP WHERE round_id=?",
                               (payout, round_id))
                record_web_game_activity(cursor, user, "MINE", currency, game["bet"], payout, payout-game["bet"])
                game["status"] = "cashed_out"
                game["payout"] = payout
                game["bombs"] = [int(x) for x in (json.loads(row[4]) if isinstance(row[4], str) else row[4])]
            connection.commit()
        mine_net = int(payout) - int(game.get("bet", 0))
        schedule_web_coin_log(
            {"id": user.get("id"), "display_name": user.get("display_name") or user.get("username") or "Player", "currency": currency},
            "MINE", "WIN", mine_net, int(score), int(score) + int(payout),
            f"BET: {int(game.get('bet', 0)):,} / 盤面: {game.get('size')}×{game.get('size')} / 爆弾: {game.get('bomb_count')} / 安全マス: {len(game.get('revealed', []))} / CASH OUT",
            int(payout),
        )
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "game": game})
    except Exception:
        app.logger.exception("Mine cashout failed")
        return jsonify({"error": "cashout_failed", "message": "CASH OUTに失敗しました。"}), 503


@app.route("/plinko")
def web_plinko_page():
    if not session.get("user"):
        return redirect("/login")
    return send_from_directory(str(WEB_DIR), "plinko.html")


def _simulate_plinko_2d(rows=16):
    """Simulate a continuous Plinko path and never finish above the pockets."""
    import math
    import random

    rows = max(8, min(24, int(rows)))
    rng = random.SystemRandom()
    center, top, slot_y = 540.0, 41.0, 726.0
    spacing = min(44.0, 760.0 / (rows + 1))
    row_gap = (slot_y - top) / (rows - 1)
    x, y = center, 12.0
    vx, vy = rng.uniform(-100.0, 100.0), 0.0
    radius, peg_radius = 14.0, min(5.5, spacing * 0.125)
    gravity, restitution = 1550.0, 0.28
    dt = 1.0 / 480.0
    pegs = []
    for row in range(rows):
        visible = row + 2
        py = top + row * row_gap
        for j in range(visible + 1):
            pegs.append((center - visible * spacing / 2 + j * spacing, py))

    frames = [[round(x, 2), round(y, 2)]]
    left_bound = center - (rows + 1) * spacing / 2 - 24.0
    right_bound = center + (rows + 1) * spacing / 2 + 24.0
    pocket = None
    pocket_left = pocket_right = None

    # Continue the actual physics until the ball clears the final peg row.
    # There is no elapsed-time or frame-count cutoff.
    tick = 0
    while y < slot_y + radius + peg_radius:
        vy += gravity * dt
        x += vx * dt
        y += vy * dt

        if x < left_bound + radius:
            x, vx = left_bound + radius, abs(vx) * restitution
        elif x > right_bound - radius:
            x, vx = right_bound - radius, -abs(vx) * restitution

        for px, py in pegs:
            dx, dy = x - px, y - py
            min_dist = radius + peg_radius
            d2 = dx * dx + dy * dy
            if d2 < min_dist * min_dist:
                dist = math.sqrt(d2)
                if dist < 1e-6:
                    speed = math.hypot(vx, vy)
                    nx, ny = (-vx / speed, -vy / speed) if speed > 1e-6 else (0.0, -1.0)
                else:
                    nx, ny = dx / dist, dy / dist
                overlap = min_dist - dist
                x += nx * overlap
                y += ny * overlap
                vn = vx * nx + vy * ny
                if vn < 0:
                    impulse = (1.0 + restitution) * vn
                    vx -= impulse * nx
                    vy -= impulse * ny
                    vx *= 0.985

        if tick % 2 == 0:
            frames.append([round(x, 2), round(y, 2)])
        # Keep peg collisions active through the lowest peg row.
        tick += 1

    left_edge = center - (rows + 1) * spacing / 2
    pocket = max(0, min(rows, int(math.floor((x - left_edge) / spacing))))
    pocket_left = left_edge + pocket * spacing + radius * 0.35
    pocket_right = pocket_left + spacing - radius * 0.7

    # Continue the same trajectory down inside the selected pocket until the
    # whole ball clears the 43px pocket body. Side walls prevent crossing bins.
    pocket_tick = 0
    while y < slot_y + 43 + radius + 2:
        vy += gravity * dt
        x += vx * dt
        y += vy * dt
        if x < pocket_left:
            x, vx = pocket_left, abs(vx) * 0.22
        elif x > pocket_right:
            x, vx = pocket_right, -abs(vx) * 0.22
        if pocket_tick % 2 == 0:
            frames.append([round(x, 2), round(y, 2)])
        pocket_tick += 1

    if not frames or frames[-1] != [round(x, 2), round(y, 2)]:
        frames.append([round(x, 2), round(y, 2)])
    return frames, pocket


def _plinko_multipliers(rows=16, risk="medium"):
    """Return symmetric multipliers calibrated to about 95% RTP where the base RTP exceeds 100%."""
    curves = {
        "low":    [3.0, 2.2, 1.8, 1.5, 1.3, 1.15, 1.05, 0.95, 0.85, 0.95, 1.05, 1.15, 1.3, 1.5, 1.8, 2.2, 3.0],
        "medium": [16, 9, 4, 2, 1.5, 1.2, 1, 0.75, 0.5, 0.75, 1, 1.2, 1.5, 2, 4, 9, 16],
        "high":   [100, 40, 15, 6, 3, 1.5, 0.8, 0.4, 0.2, 0.4, 0.8, 1.5, 3, 6, 15, 40, 100],
    }
    # Per-row/risk scaling factors; only configurations whose original RTP exceeded 100% are adjusted.
    rtp_scales = {
        "low": {8: 0.854233, 9: 0.860672, 10: 0.885813, 11: 0.889409, 12: 0.908013, 13: 0.912262, 14: 0.924642, 15: 0.925679, 16: 0.936805},
        "medium": {9: 0.785657, 10: 0.861342, 11: 0.887073, 12: 0.945434},
        "high": {9: 0.408410, 10: 0.502168, 11: 0.584970, 12: 0.676766, 13: 0.752328, 14: 0.834635, 15: 0.908002},
    }
    risk = str(risk).lower()
    risk = {"med": "medium", "mid": "medium", "normal": "medium"}.get(risk, risk)
    rows = max(8, min(24, int(rows)))
    if rows == 8 and risk == "medium":
        values = [3.8, 2.4, 1.4, 0.75, 0.45, 0.75, 1.4, 2.4, 3.8]
    elif rows == 8 and risk == "high":
        values = [5.2, 2.6, 1.1, 0.5, 0.25, 0.5, 1.1, 2.6, 5.2]
    else:
        base = curves.get(risk, curves["medium"])
        count = rows + 1
        values = []
        for index in range(count):
            position = index * 16 / (count - 1)
            low = int(position)
            high = min(16, low + 1)
            fraction = position - low
            values.append(base[low] * (1 - fraction) + base[high] * fraction)
    scale = rtp_scales.get(risk, {}).get(rows, 1.0)
    return [round(value * scale, 2) for value in values]


@app.route("/api/owo/events", methods=["GET"])
def web_owo_score_events():
    """Push OWO balance changes to browsers by polling Turso."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"authenticated": False}), 401
    if not TURSO_DATABASE_URL or not TURSO_AUTH_TOKEN:
        return jsonify({"error": "database_unavailable"}), 503
    user_id = str(user["id"])
    def stream():
        previous_balance = None
        last_heartbeat = time.monotonic()
        while True:
            try:
                with pooled_connection() as connection:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT balance FROM web_owo_balances WHERE user_id=?",
                            (user_id,),
                        )
                        row = cursor.fetchone()
                balance = int(row[0] or 0) if row else 0
                if balance != previous_balance:
                    yield "event: balance\ndata: " + json.dumps({"balance": balance}) + "\n\n"
                    previous_balance = balance
                    last_heartbeat = time.monotonic()
                elif time.monotonic() - last_heartbeat >= 15:
                    yield ": keepalive\n\n"
                    last_heartbeat = time.monotonic()
                time.sleep(1)
            except GeneratorExit:
                raise
            except Exception:
                app.logger.exception("OWO balance event stream failed")
                return
    response = Response(stream(), mimetype="text/event-stream")
    response.headers["Cache-Control"] = "no-cache, no-transform"
    response.headers["X-Accel-Buffering"] = "no"
    response.headers["Connection"] = "keep-alive"
    return response


@app.route("/api/plinko/balance", methods=["GET"])
def web_plinko_score():
    """Fast, dedicated live OWO balance read for the Plinko HUD."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"authenticated": False}), 401
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503
    try:
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id=?",
                    (str(user["id"]),),
                )
                row = cursor.fetchone()
                score = int(row[0] or 0) if row else 0
        response = jsonify({"authenticated": True, "owo_balance": score})
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response
    except Exception:
        app.logger.exception("Plinko live balance read failed")
        return jsonify({"error": "balance_unavailable"}), 503


@app.route("/api/plinko/play", methods=["POST"])
def web_plinko_play():
    """Reserve a Plinko bet immediately; payout is credited only at pocket arrival."""
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable", "message": "OWOデータベースに接続できません。"}), 503

    payload = request.get_json(silent=True) or {}
    try:
        raw_bet = payload.get("bet", payload.get("stake", payload.get("amount", 100)))
        if isinstance(raw_bet, str):
            raw_bet = raw_bet.replace(",", "").replace("OWO", "").strip()
        bet = int(float(raw_bet))
        rows = int(float(payload.get("rows", 12)))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_input", "message": "BETとROWSは数値で指定してください。"}), 400

    risk = str(payload.get("risk", "med") or "med").strip().lower()
    risk = {"med": "medium", "mid": "medium", "normal": "medium"}.get(risk, risk)
    if risk not in ("low", "medium", "high"):
        risk = "medium"
    if bet < 1 or bet > 1000000:
        return jsonify({"error": "invalid_bet", "message": "BETは1〜1,000,000 OWOにしてください。"}), 400
    if rows < 8 or rows > 16:
        return jsonify({"error": "invalid_rows", "message": "ROWSは8〜16にしてください。"}), 400

    raw_steps = payload.get("steps")
    if not isinstance(raw_steps, list) or len(raw_steps) != rows:
        return jsonify({"error": "invalid_steps", "message": "球の経路が不正です。"}), 400
    if any(type(step) is not int or step not in (0, 1) for step in raw_steps):
        return jsonify({"error": "invalid_steps", "message": "球の経路が不正です。"}), 400

    steps = raw_steps
    pocket = sum(steps)
    multiplier = _plinko_multipliers(rows, risk)[pocket]
    gross_payout = int(math.floor(bet * multiplier + 0.5))
    user_id = str(user["id"])
    settlement_id = secrets.token_urlsafe(24)

    try:
        payout, vip_cashback, is_vip = web_vip_adjust_settlement(user_id, bet, gross_payout)
        with pooled_connection() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_plinko_pending (
                        settlement_id TEXT PRIMARY KEY,
                        user_id TEXT NOT NULL,
                        stake BIGINT NOT NULL,
                        payout BIGINT NOT NULL,
                        vip_cashback BIGINT NOT NULL DEFAULT 0,
                        multiplier DOUBLE PRECISION NOT NULL,
                        pocket INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        settled_at TEXT
                    )
                """)
                cursor.execute(
                    "INSERT INTO web_owo_balances(user_id,balance) VALUES(?,0) ON CONFLICT(user_id) DO NOTHING",
                    (user_id,),
                )
                cursor.execute(
                    "SELECT balance FROM web_owo_balances WHERE user_id=?",
                    (user_id,),
                )
                before = int((cursor.fetchone() or [0])[0] or 0)
                if before < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "OWO残高が足りません。", "balance": before}), 400
                after = before - bet
                cursor.execute(
                    "UPDATE web_owo_balances SET balance=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                    (after, user_id),
                )
                cursor.execute("""
                    INSERT INTO web_plinko_pending
                    (settlement_id,user_id,stake,payout,vip_cashback,multiplier,pocket,status)
                    VALUES(?,?,?,?,?,?,?,'pending')
                """, (settlement_id, user_id, bet, payout, vip_cashback, multiplier, pocket))
            connection.commit()
        return jsonify({
            "ok": True, "settlement_id": settlement_id, "bet": bet,
            "rows": rows, "risk": risk, "steps": steps, "pocket": pocket,
            "multiplier": multiplier, "payout": payout,
            "vip_cashback": vip_cashback, "is_vip": is_vip,
            "balance": after, "status": "pending",
        })
    except Exception:
        app.logger.exception("OWO PLINKO bet reservation failed")
        return jsonify({"error": "play_failed", "message": "ベットの確定に失敗しました。残高を確認してください。"}), 503


@app.route("/api/plinko/settle", methods=["POST"])
def web_plinko_settle():
    """Credit the payout once, after the client has completed the landing animation."""
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    payload = request.get_json(silent=True) or {}
    settlement_id = str(payload.get("settlement_id") or "")
    if not settlement_id or len(settlement_id) > 128:
        return jsonify({"error": "invalid_settlement", "message": "精算情報が不正だよ。"}), 400

    user_id = str(user["id"])
    try:
        with pooled_connection() as connection:
                with connection.cursor() as cursor:
                    cursor.execute("""
                        SELECT stake,payout,vip_cashback,multiplier,pocket,status
                        FROM web_plinko_pending
                        WHERE settlement_id=? AND user_id=?
                    """, (settlement_id, user_id))
                    row = cursor.fetchone()
                    if not row:
                        connection.rollback()
                        return jsonify({"error": "settlement_not_found", "message": "精算情報が見つからないよ。"}), 404
                    stake, payout, vip_cashback = int(row[0]), int(row[1]), int(row[2])
                    multiplier, pocket, status = float(row[3]), int(row[4]), str(row[5])
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (user_id,))
                    score_row = cursor.fetchone()
                    before = int(score_row[0] or 0) if score_row else 0
                    if status == "settled":
                        connection.commit()
                        return jsonify({"ok": True, "already_settled": True, "balance": before,
                                        "stake": stake, "payout": payout, "vip_cashback": vip_cashback,
                                        "multiplier": multiplier, "pocket": pocket})
                    after = before + payout + vip_cashback
                    cursor.execute("UPDATE web_owo_balances SET balance=?,updated_at=CURRENT_TIMESTAMP WHERE user_id=?",
                                   (after, user_id))
                    cursor.execute("""
                        UPDATE web_plinko_pending SET status='settled',settled_at=CURRENT_TIMESTAMP
                        WHERE settlement_id=? AND user_id=?
                    """, (settlement_id, user_id))
                connection.commit()
        net_change = payout + vip_cashback - stake
        record_coin({"type": "web_plinko_play", "user_id": user_id, "stake": stake,
                     "multiplier": multiplier, "payout": payout, "vip_cashback": vip_cashback,
                     "is_vip": bool(vip_cashback), "before": before - stake,
                     "after": after, "net_change": net_change, "pocket": pocket, "source": "web"})
        schedule_web_coin_log(
            user, "プリンコ", "結果", net_change, before - stake, after,
            f"投入: {stake:,} score / 払い戻し: {payout:,} score / 倍率: x{multiplier:g} / 純増減: {net_change:+,} score / ポケット: {pocket}",
            payout=payout,
        )
        return jsonify({"ok": True, "stake": stake, "payout": payout, "vip_cashback": vip_cashback,
                        "multiplier": multiplier, "pocket": pocket, "balance": after,
                        "net_change": net_change})
    except Exception:
        app.logger.exception("Could not settle Plinko play")
        return jsonify({"error": "settlement_failed", "message": "払い戻しの精算に失敗したよ。再読み込みして確認してね。"}), 503

@app.route("/roulette")
def web_roulette_page():
    return send_from_directory(str(WEB_DIR), "roulette.html")


@app.route("/roulette-chip-sound")
def web_roulette_chip_sound():
    audio_b64 = (WEB_DIR / "roulette-chip.mp3.b64").read_text(encoding="ascii")
    return Response(base64.b64decode(audio_b64), mimetype="audio/mpeg",
                    headers={"Cache-Control": "public, max-age=31536000"})


ROULETTE_WHEEL_ORDER = [
    0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8,
    23, 10, 5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12,
    35, 3, 26,
]
ROULETTE_WEB_RED = {
    1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36
}


@app.route("/api/roulette/spin", methods=["POST"])
def web_roulette_spin():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required", "message": "Discord連携が必要です。"}), 401
    csrf = session.get("web_csrf_token")
    supplied_csrf = request.headers.get("X-CSRF-Token", "")
    if not csrf or not supplied_csrf or not secrets.compare_digest(csrf, supplied_csrf):
        return jsonify({"error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403

    payload = request.get_json(silent=True) or {}
    currency = str(payload.get("currency", "$")).upper()
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    raw_bets = payload.get("bets")
    if not isinstance(raw_bets, list) or not raw_bets or len(raw_bets) > 100:
        return jsonify({"error": "invalid_bets", "message": "チップを置いてからスピンしてね。"}), 400

    valid_types = {"number", "split", "corner", "red", "black", "odd", "even", "low", "high", "dozen1", "dozen2", "dozen3", "column1", "column2", "column3"}
    bets = []
    total_stake = 0
    try:
        for item in raw_bets:
            if not isinstance(item, dict):
                raise ValueError
            bet_type = str(item.get("type", ""))
            raw_value = item.get("value", 0)
            amount = int(item.get("amount", 0))
            if bet_type not in valid_types or amount < 1 or amount > 1000000:
                raise ValueError
            if bet_type == "number":
                value = int(raw_value)
                if not 0 <= value <= 36:
                    raise ValueError
            elif bet_type in ("split", "corner"):
                nums = sorted(int(part) for part in str(raw_value).split(","))
                if len(nums) != (2 if bet_type == "split" else 4) or len(set(nums)) != len(nums):
                    raise ValueError
                if any(n < 0 or n > 36 for n in nums):
                    raise ValueError
                def roulette_position(n):
                    return None if n == 0 else ((n - 1) // 3, 2 - ((n - 1) % 3))
                if bet_type == "split":
                    if 0 in nums:
                        valid = next(n for n in nums if n != 0) in (1, 2, 3)
                    else:
                        c1, r1 = roulette_position(nums[0])
                        c2, r2 = roulette_position(nums[1])
                        valid = (r1 == r2 and abs(c1-c2) == 1) or (c1 == c2 and abs(r1-r2) == 1)
                    if not valid:
                        raise ValueError
                else:
                    if 0 in nums:
                        raise ValueError
                    positions = [roulette_position(n) for n in nums]
                    cols = sorted({p[0] for p in positions})
                    rows = sorted({p[1] for p in positions})
                    valid = len(cols) == 2 and len(rows) == 2 and set(positions) == {(c, r) for c in cols for r in rows}
                    if not valid:
                        raise ValueError
                value = ",".join(str(n) for n in nums)
            else:
                value = 0
            total_stake += amount
            bets.append({"type": bet_type, "value": value, "amount": amount})
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_bets", "message": "賭け内容を確認してね。"}), 400

    if total_stake < 1 or total_stake > 1000000:
        return jsonify({"error": "stake_range", "message": "合計投入額は1〜1,000,000 MTCにしてね。"}), 400

    # 出目は画面上の物理ボールが実際に止まったポケットを受け取る。
    # サーバー側で別の数字を先に抽選してボールを誘導する処理は行わない。
    try:
        landed = int(payload.get("landed_number"))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "invalid_result", "message": "抽選結果を確認できません。"}), 400
    if landed not in ROULETTE_WHEEL_ORDER:
        return jsonify({"error": "invalid_result", "message": "抽選結果が不正です。"}), 400
    color = "green" if landed == 0 else ("red" if landed in ROULETTE_WEB_RED else "black")
    payout = 0
    winning = []
    for bet in bets:
        kind, value, amount = bet["type"], bet["value"], bet["amount"]
        won = False
        multiplier = 0
        if kind == "number":
            won, multiplier = landed == value, 36
        elif kind == "split":
            won, multiplier = landed in [int(n) for n in value.split(",")], 18
        elif kind == "corner":
            won, multiplier = landed in [int(n) for n in value.split(",")], 9
        elif kind == "red":
            won, multiplier = color == "red", 2
        elif kind == "black":
            won, multiplier = color == "black", 2
        elif kind == "odd":
            won, multiplier = landed != 0 and landed % 2 == 1, 2
        elif kind == "even":
            won, multiplier = landed != 0 and landed % 2 == 0, 2
        elif kind == "low":
            won, multiplier = 1 <= landed <= 18, 2
        elif kind == "high":
            won, multiplier = 19 <= landed <= 36, 2
        elif kind.startswith("dozen"):
            group = int(kind[-1])
            won, multiplier = (group - 1) * 12 < landed <= group * 12, 3
        elif kind.startswith("column"):
            column = int(kind[-1])
            won, multiplier = landed != 0 and (landed - 1) % 3 == column - 1, 3
        returned = amount * multiplier if won else 0
        payout += returned
        if won:
            winning.append({"type": kind, "value": value, "amount": amount, "payout": returned})

    payout, vip_cashback, is_vip = web_vip_adjust_settlement(str(user["id"]), total_stake, payout)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                before = web_hl_score(cursor, str(user["id"]), currency)
                if before < total_stake:
                    return jsonify({"error":"insufficient_score","balance":before,"required":total_stake,
                                    "message":"残高が足りないよ。必要額は"+currency+format(total_stake,",")+"。"}), 400
                after = before - total_stake + payout + vip_cashback
                web_hl_set_score(cursor, str(user["id"]), after, currency)
    except Exception:
        app.logger.exception("Roulette balance settlement failed")
        return jsonify({"error":"database_error","message":"残高の更新に失敗したよ。"}), 503

    record_coin({
        "type": "web_roulette",
        "user_id": str(user["id"]),
        "bets": bets,
        "number": landed,
        "color": color,
        "stake": total_stake,
        "payout": payout,
        "vip_cashback": vip_cashback,
        "is_vip": is_vip,
        "before": before,
        "after": after,
        "net_change": after - before,
        "source": "web",
    })
    schedule_web_coin_log(
        {**user, "currency": currency}, "ルーレット", "プレイ精算", after - before, before, after,
        f"出目: {landed} ({color}) / 投入: {total_stake:,} score / 払い戻し: {payout:,} score / VIP還元: {vip_cashback:,} score / 純増減: {after - before:+,} score / 賭け数: {len(bets)}",
        payout=int(payout)
    )
    return jsonify({
        "ok": True,
        "number": landed,
        "color": color,
        "total_stake": total_stake,
        "total_payout": payout,
        "net_change": after - before,
        "balance": after,
        "currency": currency,
        "winning_bets": winning,
    })



@app.route("/coinflip")
def web_coinflip_page():
    response = send_from_directory(str(WEB_DIR), "coinflip.html", max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route("/api/coinflip/state")
def web_coinflip_state():
    user = session.get("user")
    if not user:
        return jsonify({"error": "login_required"}), 401
    currency = request.args.get("currency", "$")
    if currency not in ("$", "OWO"):
        return jsonify({"error": "invalid_currency"}), 400
    try:
        if currency == "$":
            score = web_read_score(user["id"])
        else:
            score = web_read_owo_score(user["id"])
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_limits (
                        user_id TEXT NOT NULL, currency TEXT NOT NULL,
                        last_bet BIGINT NOT NULL, last_won BOOLEAN NOT NULL DEFAULT TRUE,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, currency))
                """)
                cursor.execute("SELECT last_bet,last_won FROM web_coinflip_limits WHERE user_id=? AND currency=?",
                               (str(user["id"]), currency))
                row = cursor.fetchone()
        return jsonify({"balance": score, "previous_bet": int(row[0]) if row else None,
                        "previous_won": bool(row[1]) if row else None, "payout_multiplier": 1.95,
                        "max_bet": 1000000})
    except Exception:
        app.logger.exception("Coinflip state failed")
        return jsonify({"error": "database_unavailable"}), 503


@app.route("/api/coinflip/play", methods=["POST"])
def web_coinflip_play():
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
    if not TURSO_DATABASE_URL:
        return jsonify({"error": "database_unavailable"}), 503

    outcome = secrets.choice(("heads", "tails"))
    won = outcome == choice
    payout = int(bet * 1.95) if won else 0
    user_id = str(user["id"])
    payout, vip_cashback, is_vip = web_vip_adjust_settlement(user_id, bet, payout)
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_limits (
                        user_id TEXT NOT NULL, currency TEXT NOT NULL,
                        last_bet BIGINT NOT NULL, last_won BOOLEAN NOT NULL DEFAULT TRUE,
                        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (user_id, currency))
                """)
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_coinflip_rounds (
                        round_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
                        currency TEXT NOT NULL, bet BIGINT NOT NULL,
                        choice TEXT NOT NULL, outcome TEXT NOT NULL,
                        payout BIGINT NOT NULL, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)
                """)
                cursor.execute("SELECT last_bet,last_won FROM web_coinflip_limits WHERE user_id=? AND currency=?",
                               (user_id, currency))
                limit_row = cursor.fetchone()
                if currency == "$":
                    cursor.execute("INSERT INTO bot_json_data (data_key,payload) VALUES (?,'{}') ON CONFLICT (data_key) DO NOTHING",
                                   (SCORE_DATA_KEY,))
                    cursor.execute("SELECT COALESCE((json_extract(payload, '$.' || json_quote(?))),0) FROM bot_json_data WHERE data_key=?",
                                   (user_id, SCORE_DATA_KEY))
                    current = int(cursor.fetchone()[0] or 0)
                else:
                    cursor.execute("INSERT INTO web_owo_balances (user_id,balance) VALUES (?,0) ON CONFLICT (user_id) DO NOTHING",
                                   (user_id,))
                    cursor.execute("SELECT balance FROM web_owo_balances WHERE user_id=?", (user_id,))
                    current = int(cursor.fetchone()[0])

                if current < bet:
                    connection.rollback()
                    return jsonify({"error": "insufficient_balance", "message": "残高が足りないよ。"}), 400

                new_score = current - bet + payout + vip_cashback
                if currency == "$":
                    cursor.execute("""
                        UPDATE bot_json_data SET payload=json_set(COALESCE(payload,'{}'),
                            '$.' || json_quote(?),?) WHERE data_key=?
                    """, (user_id, new_score, SCORE_DATA_KEY))
                else:
                    cursor.execute("UPDATE web_owo_balances SET balance=? WHERE user_id=?", (new_score, user_id))

                cursor.execute("""
                    INSERT INTO web_coinflip_limits (user_id,currency,last_bet,last_won,updated_at)
                    VALUES (?,?,?,?,CURRENT_TIMESTAMP)
                    ON CONFLICT (user_id,currency) DO UPDATE
                    SET last_bet=EXCLUDED.last_bet,last_won=EXCLUDED.last_won,updated_at=CURRENT_TIMESTAMP
                """, (user_id, currency, bet, won))
                cursor.execute("""
                    INSERT INTO web_coinflip_rounds (user_id,currency,bet,choice,outcome,payout)
                    VALUES (?,?,?,?,?,?)
                """, (user_id, currency, bet, choice, outcome, payout))
            connection.commit()

        net = payout + vip_cashback - bet
        log_user = {"id": user_id, "username": str(user.get("username") or user_id), "currency": currency}
        detail = (f"BET：{bet:,} {currency}\n予想：{'表' if choice == 'heads' else '裏'}\n"
                  f"結果：{'表' if outcome == 'heads' else '裏'}\n配当：{payout:,} {currency}")
        schedule_web_coin_log(log_user, "COIN FLIP", "WIN" if won else "LOSS",
                              net, current, new_score, detail, payout=payout)
        return jsonify({"ok": True, "outcome": outcome, "won": won, "bet": bet,
                        "payout": payout, "vip_cashback": vip_cashback, "is_vip": is_vip, "net": net, "balance": new_score, "multiplier": 1.95})
    except Exception:
        app.logger.exception("Coinflip play failed")
        return jsonify({"error": "play_failed", "message": "プレイ処理に失敗したよ。残高を確認してね。"}), 503


@app.route("/logout", methods=["POST"])
def web_logout():
    session.clear()
    return jsonify({"ok": True})


@app.route("/api/win-feed")
def web_api_win_feed():
    if not TURSO_DATABASE_URL:
        return jsonify({"entries": []})
    try:
        limit = max(1, min(50, int(request.args.get("limit", "20"))))
        with connect() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS web_game_activity (
                        activity_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        user_id TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        game_name TEXT NOT NULL,
                        currency TEXT NOT NULL,
                        bet BIGINT NOT NULL DEFAULT 0,
                        win_amount BIGINT NOT NULL DEFAULT 0,
                        net_result BIGINT NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                    )
                """)
                ensure_column(cursor, "web_game_activity", "activity_id INTEGER")
                ensure_column(cursor, "web_game_activity", "user_id TEXT NOT NULL DEFAULT ''")
                ensure_column(cursor, "web_game_activity", "display_name TEXT NOT NULL DEFAULT 'Player'")
                ensure_column(cursor, "web_game_activity", "game_name TEXT NOT NULL DEFAULT 'GAME'")
                ensure_column(cursor, "web_game_activity", "currency TEXT NOT NULL DEFAULT 'MTC'")
                ensure_column(cursor, "web_game_activity", "bet BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "win_amount BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "net_result BIGINT NOT NULL DEFAULT 0")
                ensure_column(cursor, "web_game_activity", "created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP")
                cursor.execute("""
                    SELECT display_name, game_name, currency, bet, win_amount,
                           created_at, net_result
                    FROM web_game_activity
                    WHERE net_result > 0 AND UPPER(currency) = 'OWO'
                    ORDER BY created_at DESC, activity_id DESC
                    LIMIT ?
                """, (limit,))
                rows = cursor.fetchall()
        return jsonify({"entries": [{
            "display_name": row[0], "game": row[1], "currency": row[2],
            "bet": int(row[3]), "win_amount": int(row[4]),
            "created_at": to_isoformat(row[5]), "net_result": int(row[6])
        } for row in rows]})
    except Exception:
        app.logger.exception("Could not load shared WIN FEED")
        return jsonify({"error": "win_feed_unavailable"}), 503


@app.route("/api/win-feed/stream")
def web_api_win_feed_stream():
    def events():
        while True:
            yield "event: refresh\ndata: {}\n\n"
            __import__("time").sleep(8)
    return Response(events(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache",
                             "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})



# ==================================================
# CHICKEN ROAD — Mbot Web virtual-score game
# ==================================================
CHICKEN_ROAD_DIFFICULTIES = {
    "easy": {"fail_prob": 0.08, "multipliers": [1.03,1.07,1.12,1.17,1.23,1.29,1.36,1.44,1.53,1.63,1.75,1.88,2.04,2.22,2.45,2.72,3.06,3.50,4.08,4.90]},
    "medium": {"fail_prob": 0.16, "multipliers": [1.12,1.28,1.47,1.70,1.98,2.33,2.76,3.31,4.03,4.98,6.26,8.05,10.60,14.40,20.30,30.10,47.50,81.00,152.00,320.00]},
    "hard": {"fail_prob": 0.25, "multipliers": [1.25,1.62,2.12,2.82,3.80,5.20,7.25,10.30,14.90,22.10,33.80,53.50,88.00,152.00,278.00,540.00,1140.00,2650.00]},
    "hardcore": {"fail_prob": 0.40, "multipliers": [1.60,2.65,4.50,7.80,13.80,25.00,46.50,89.00,176.00,360.00,765.00,1700.00,4000.00,10000.00]},
}

def chicken_multiplier_for_round(difficulty, steps):
    steps = max(0, int(steps))
    config = CHICKEN_ROAD_DIFFICULTIES.get(difficulty)
    if config and steps:
        return config["multipliers"][min(steps, len(config["multipliers"])) - 1]
    return round(1 + steps * .22, 2)

def chicken_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_chicken_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT, user_id TEXT NOT NULL,
            currency TEXT NOT NULL, bet BIGINT NOT NULL, steps INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'active', created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
    """)
    ensure_column(cursor, "web_chicken_rounds", "difficulty TEXT NOT NULL DEFAULT 'legacy'")
    cursor.execute("""CREATE UNIQUE INDEX IF NOT EXISTS web_chicken_one_active
        ON web_chicken_rounds(user_id,currency) WHERE status='active'""")

def chicken_currency(user, requested=None):
    if requested in ("MTC", "OWO"):
        return requested
    prefs = web_get_preferences(str(user["id"]))
    return "OWO" if prefs.get("currency") == "OWO" else "MTC"

@app.get("/api/chicken/state")
def api_chicken_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"error":"login_required"}), 401
    currency = chicken_currency(user, request.args.get("currency"))
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (str(user["id"]),))
                row = cursor.fetchone()
                if row:
                    currency = row[3]
                score = excavation_read_score(cursor, str(user["id"]), currency)
            connection.commit()
        active = {"round_id":int(row[0]),"bet":int(row[1]),"steps":int(row[2]),
                  "currency":row[3],"difficulty":row[4],
                  "multiplier":chicken_multiplier_for_round(row[4],row[2])} if row else None
        return jsonify({"balance":score,"currency":currency,"active":active})
    except Exception:
        app.logger.exception("Chicken state failed")
        return jsonify({"error":"state_unavailable"}),503

@app.post("/api/chicken/start")
def api_chicken_start():
    user = session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    data = request.get_json(silent=True) or {}
    currency = chicken_currency(user, data.get("currency"))
    difficulty = str(data.get("difficulty") or "legacy")
    if difficulty not in ("legacy", *CHICKEN_ROAD_DIFFICULTIES.keys()):
        return jsonify({"error":"invalid_difficulty","message":"難易度を確認してね。"}),400
    try:
        bet = int(data.get("bet"))
    except (TypeError,ValueError):
        return jsonify({"error":"invalid_bet","message":"BETを確認してね。"}),400
    if bet < 1 or bet > 1000000:
        return jsonify({"error":"invalid_bet","message":"BETは1〜1,000,000で指定してね。"}),400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT ?",(uid,))
                cursor.execute("SELECT 1 FROM web_chicken_rounds WHERE user_id=? AND status='active' LIMIT 1",(uid,))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"error":"active_round","message":"進行中のゲームがあるよ。"}),409
                score = excavation_read_score(cursor,uid,currency,lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"error":"insufficient_balance","message":"選択した通貨の残高が足りないよ。"}),400
                excavation_write_score(cursor,uid,currency,score-bet)
                cursor.execute("INSERT INTO web_chicken_rounds(user_id,currency,bet,difficulty) VALUES(?,?,?,?) RETURNING round_id",(uid,currency,bet,difficulty))
                rid = int(cursor.fetchone()[0])
            connection.commit()
        schedule_web_coin_log({**user, "currency": currency},"CHICKEN ROAD","BET",-bet,score,score-bet,f"Currency: {currency} / BET: {bet:,}",0)
        return jsonify({"ok":True,"round_id":rid,"balance":score-bet,"currency":currency})
    except sqlite3.IntegrityError:
        return jsonify({"error":"active_round","message":"進行中のゲームがあるよ。"}),409
    except Exception:
        app.logger.exception("Chicken start failed")
        return jsonify({"error":"start_failed","message":"ゲームを開始できなかったよ。"}),503

@app.post("/api/chicken/step")
def api_chicken_step():
    import random
    user = session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1",(uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error":"no_round","message":"先にBETしてスタートしてね。"}),409
                rid,bet,steps,currency,difficulty = int(row[0]),int(row[1]),int(row[2])+1,row[3],row[4]
                config = CHICKEN_ROAD_DIFFICULTIES.get(difficulty)
                crashed = (random.random() < config["fail_prob"]) if config else (random.random() < min(.10+(steps-1)*.055,.72))
                cursor.execute("UPDATE web_chicken_rounds SET steps=?,status=?,finished_at=CASE WHEN ? THEN CURRENT_TIMESTAMP ELSE NULL END WHERE round_id=?",(steps,"lost" if crashed else "active",crashed,rid))
                score = excavation_read_score(cursor,uid,currency)
                if crashed:
                    record_web_game_activity(cursor,user,"CHICKEN ROAD",currency,bet,0,-bet)
                multiplier = chicken_multiplier_for_round(difficulty,steps)
            connection.commit()
        return jsonify({"ok":True,"balance":score,"steps":steps,"multiplier":multiplier,"crashed":crashed,"currency":currency})
    except Exception:
        app.logger.exception("Chicken step failed")
        return jsonify({"error":"step_failed","message":"進行に失敗したよ。"}),503

@app.post("/api/chicken/cashout")
def api_chicken_cashout():
    user = session.get("user")
    if not isinstance(user,dict) or not user.get("id"):
        return jsonify({"error":"login_required"}),401
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                chicken_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,currency,difficulty FROM web_chicken_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1",(uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"error":"no_round","message":"キャッシュアウトできるゲームがないよ。"}),409
                rid,bet,steps,currency,difficulty = int(row[0]),int(row[1]),int(row[2]),row[3],row[4]
                config = CHICKEN_ROAD_DIFFICULTIES.get(difficulty)
                if steps < 1:
                    connection.rollback()
                    return jsonify({"error":"no_safe_step","message":"まだ進んでいないよ。"}),409
                multiplier = chicken_multiplier_for_round(difficulty,steps)
                payout = int(round(bet*multiplier))
                score = excavation_read_score(cursor,uid,currency,lock=True)
                excavation_write_score(cursor,uid,currency,score+payout)
                cursor.execute("UPDATE web_chicken_rounds SET status='cashed_out',finished_at=CURRENT_TIMESTAMP WHERE round_id=?",(rid,))
                record_web_game_activity(cursor,user,"CHICKEN ROAD",currency,bet,payout,payout-bet)
            connection.commit()
        schedule_web_coin_log({**user, "currency": currency},"CHICKEN ROAD","CASH OUT",payout,score,score+payout,f"Currency: {currency} / BET: {bet:,} / STEP: {steps} / MULTIPLIER: {multiplier:.2f}x",payout)
        return jsonify({"ok":True,"balance":score+payout,"payout":payout,"multiplier":multiplier,"currency":currency})
    except Exception:
        app.logger.exception("Chicken cashout failed")
        return jsonify({"error":"cashout_failed","message":"精算に失敗したよ。"}),503



# ==================================================
# CHICKEN CLASSIC ROAD — OWO score wallet API
# ==================================================
def classic_road_ensure_table(cursor):
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS web_classic_road_rounds (
            round_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id TEXT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'OWO',
            bet BIGINT NOT NULL,
            steps INTEGER NOT NULL DEFAULT 0,
            coins INTEGER NOT NULL DEFAULT 0,
            difficulty TEXT NOT NULL DEFAULT 'easy',
            status TEXT NOT NULL DEFAULT 'active',
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            finished_at TEXT
        )
    """)
    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS web_classic_road_one_active ON web_classic_road_rounds(user_id) WHERE status='active'")

def classic_road_multiplier(steps, coins, difficulty):
    gains = {
        "easy": (0.055, 0.065),
        "medium": (0.095, 0.115),
        "hard": (0.165, 0.195),
        "hardcore": (0.285, 0.325),
    }
    step_gain, coin_gain = gains.get(str(difficulty).lower(), gains["easy"])
    return round(1.0 + max(0, int(steps)) * step_gain + max(0, int(coins)) * coin_gain, 2)

@app.get("/api/classic-road/state")
def api_classic_road_state():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                score = excavation_read_score(cursor, uid, "OWO")
                cursor.execute("SELECT round_id,bet,steps,coins,difficulty FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
            connection.commit()
        active = None
        if row:
            active = {"round_id": int(row[0]), "bet": int(row[1]), "steps": int(row[2]), "coins": int(row[3]), "difficulty": row[4], "multiplier": classic_road_multiplier(row[2], row[3], row[4])}
        return jsonify({"ok": True, "balance": score, "currency": "OWO", "active": active})
    except Exception:
        app.logger.exception("Classic Road state failed")
        return jsonify({"ok": False, "error": "state_unavailable", "message": "OWO残高を取得できませんでした。"}), 503

@app.post("/api/classic-road/start")
def api_classic_road_start():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required", "message": "Discordログインが必要です。"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed", "message": "ページを再読み込みしてね。"}), 403
    data = request.get_json(silent=True) or {}
    try:
        bet = int(data.get("bet"))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_bet", "message": "BETを確認してね。"}), 400
    difficulty = str(data.get("difficulty") or "easy").lower()
    if bet < 1 or bet > 1000000 or difficulty not in ("easy", "medium", "hard", "hardcore"):
        return jsonify({"ok": False, "error": "invalid_bet", "message": "BETまたは難易度が正しくありません。"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT ?", (uid,))
                cursor.execute("SELECT 1 FROM web_classic_road_rounds WHERE user_id=? AND status='active' LIMIT 1", (uid,))
                if cursor.fetchone():
                    connection.rollback()
                    return jsonify({"ok": False, "error": "active_round", "message": "進行中のゲームがあるよ。"}), 409
                score = excavation_read_score(cursor, uid, "OWO", lock=True)
                if score < bet:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "insufficient_balance", "message": "OWO残高が足りません。"}), 400
                excavation_write_score(cursor, uid, "OWO", score - bet)
                cursor.execute("INSERT INTO web_classic_road_rounds(user_id,bet,difficulty) VALUES(?,?,?) RETURNING round_id", (uid, bet, difficulty))
                round_id = int(cursor.fetchone()[0])
            connection.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "BET", -bet, score, score-bet, f"Currency: OWO / BET: {bet:,}", 0)
        return jsonify({"ok": True, "round_id": round_id, "balance": score-bet, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road start failed")
        return jsonify({"ok": False, "error": "start_failed", "message": "BETを開始できませんでした。"}), 503

@app.post("/api/classic-road/step")
def api_classic_road_step():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    try:
        coins = max(0, min(100000, int(data.get("coins", 0))))
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "invalid_coins"}), 400
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT round_id,steps,coins,difficulty FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_round", "message": "進行中のゲームがありません。"}), 409
                rid, steps, old_coins, difficulty = int(row[0]), int(row[1])+1, int(row[2]), row[3]
                coins = max(old_coins, coins)
                multiplier = classic_road_multiplier(steps, coins, difficulty)
                cursor.execute("UPDATE web_classic_road_rounds SET steps=?,coins=? WHERE round_id=?", (steps, coins, rid))
                score = excavation_read_score(cursor, uid, "OWO")
            connection.commit()
        return jsonify({"ok": True, "steps": steps, "coins": coins, "multiplier": multiplier, "balance": score})
    except Exception:
        app.logger.exception("Classic Road step failed")
        return jsonify({"ok": False, "error": "step_failed", "message": "進行を保存できませんでした。"}), 503

@app.post("/api/classic-road/cashout")
def api_classic_road_cashout():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    data = request.get_json(silent=True) or {}
    uid = str(user["id"])
    try:
        coins = max(0, min(100000, int(data.get("coins", 0))))
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps,coins,difficulty FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_round", "message": "精算できるゲームがありません。"}), 409
                rid, bet, steps, old_coins, difficulty = int(row[0]), int(row[1]), int(row[2]), int(row[3]), row[4]
                coins = max(old_coins, coins)
                if steps < 1:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_safe_step", "message": "1歩以上進んでから回収してね。"}), 409
                multiplier = classic_road_multiplier(steps, coins, difficulty)
                payout = int(round(bet * multiplier))
                score = excavation_read_score(cursor, uid, "OWO", lock=True)
                excavation_write_score(cursor, uid, "OWO", score + payout)
                cursor.execute("UPDATE web_classic_road_rounds SET coins=?,status='cashed_out',finished_at=CURRENT_TIMESTAMP WHERE round_id=?", (coins, rid))
                record_web_game_activity(cursor, user, "CHICKEN CLASSIC ROAD", "OWO", bet, payout, payout-bet)
            connection.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "CASH OUT", payout, score, score+payout, f"Currency: OWO / BET: {bet:,} / STEP: {steps} / COINS: {coins} / MULTIPLIER: {multiplier:.2f}x", payout)
        return jsonify({"ok": True, "balance": score+payout, "payout": payout, "multiplier": multiplier, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road cashout failed")
        return jsonify({"ok": False, "error": "cashout_failed", "message": "精算に失敗しました。"}), 503

@app.post("/api/classic-road/forfeit")
def api_classic_road_forfeit():
    user = session.get("user")
    if not isinstance(user, dict) or not user.get("id"):
        return jsonify({"ok": False, "error": "login_required"}), 401
    if not web_th_csrf_ok():
        return jsonify({"ok": False, "error": "csrf_failed"}), 403
    uid = str(user["id"])
    try:
        with connect() as connection:
            with connection.cursor() as cursor:
                classic_road_ensure_table(cursor)
                cursor.execute("SELECT round_id,bet,steps FROM web_classic_road_rounds WHERE user_id=? AND status='active' ORDER BY round_id DESC LIMIT 1", (uid,))
                row = cursor.fetchone()
                if not row:
                    connection.rollback()
                    return jsonify({"ok": False, "error": "no_round", "message": "精算するゲームがありません。"}), 409
                rid, bet, steps = int(row[0]), int(row[1]), int(row[2])
                score = excavation_read_score(cursor, uid, "OWO")
                cursor.execute("UPDATE web_classic_road_rounds SET status='lost',finished_at=CURRENT_TIMESTAMP WHERE round_id=?", (rid,))
            connection.commit()
        schedule_web_coin_log({**user, "currency": "OWO"}, "CHICKEN CLASSIC ROAD", "LOSE", 0, score, score, f"Currency: OWO / BET: {bet:,} / STEP: {steps}", 0)
        return jsonify({"ok": True, "balance": score, "currency": "OWO"})
    except Exception:
        app.logger.exception("Classic Road forfeit failed")
        return jsonify({"ok": False, "error": "forfeit_failed", "message": "BETの精算に失敗しました。"}), 503


def run_web():
    port = int(os.environ.get("PORT", 8080))
    app.run(host="0.0.0.0", port=port, use_reloader=False)


# ==========================================
# ブラックジャック関連機能（ダブルダウン・終了ログ対応完全版）
# ==========================================

from PIL import Image
from io import BytesIO
import os
import random
import asyncio
import discord

# ==========================================
# 設定
# ==========================================

BJ_TIMEOUT = 300

active_blackjack_users = set()

# ==========================================
# 金額表示
# ==========================================

def bj_money(amount):
    return f"MTC {amount:,}"


def bj_money_change(amount):
    if amount > 0:
        return f"+MTC {amount:,}"
    elif amount < 0:
        return f"-MTC {abs(amount):,}"
    return "±MTC 0"


# ==========================================
# カード画像
# ==========================================

def get_card_image_path(suit, value):

    if suit == "back":
        return "cards/IMG_0678.png"

    if suit == "joker":
        return "cards/IMG_0677.png"

    suit_offsets = {
        "spade": 625,
        "club": 638,
        "diamond": 651,
        "heart": 664
    }

    if suit in suit_offsets:

        val_map = {
            "A": 1,
            "J": 11,
            "Q": 12,
            "K": 13
        }

        if isinstance(value, str) and value.upper() in val_map:
            val = val_map[value.upper()]
        else:
            val = int(value)

        file_num = suit_offsets[suit] + (val - 1)

        return f"cards/IMG_{file_num:04d}.png"

    return "cards/IMG_0678.png"


# ==========================================
# ブラックジャック用カスタム絵文字
# ==========================================

BJ_EMOJI_GUILD_SPLITS = {
    1573260159403294793: range(625, 652),
    1573260415474073660: range(652, 679),
}
BJ_EMOJI_MAP_FILE = Path(os.getenv("DATA_DIR", ".")) / "bj_emoji_map.json"
BJ_EMOJI_DONE_FILE = Path(os.getenv("DATA_DIR", ".")) / "bj_emoji_registration_done.json"
bj_emoji_map = load_json(BJ_EMOJI_MAP_FILE, {})
bj_emoji_registration_done = load_json(BJ_EMOJI_DONE_FILE, False)


def get_bj_emoji(file_number):
    data = bj_emoji_map.get(str(int(file_number)))
    if not isinstance(data, dict):
        return None
    emoji_id = data.get("id")
    emoji_name = data.get("name")
    if not emoji_id or not emoji_name:
        return None
    return f"<:{emoji_name}:{emoji_id}>"


# ユーザーが登録した54枚のカード絵文字（A〜K × 4スート + 裏面 + ジョーカー）
USER_CARD_EMOJIS = {
    ("s", 1): "<:s1:1573305697343373383>",
    ("s", 2): "<:s2:1573305750543925348>",
    ("s", 3): "<:s3:1573305820261777509>",
    ("s", 4): "<:s4:1573305883780456590>",
    ("s", 5): "<:s5:1573305934590124132>",
    ("s", 6): "<:s6:1573305990915563700>",
    ("s", 7): "<:s7:1573306049010733086>",
    ("s", 8): "<:s8:1573306098960564264>",
    ("s", 9): "<:s9:1573306153524265101>",
    ("s", 10): "<:s10:1573306233044078723>",
    ("s", 11): "<:s11:1573306310282317834>",
    ("s", 12): "<:s12:1573306431963402341>",
    ("s", 13): "<:s13:1573306500405788732>",
    ("q", 1): "<:q1:1573306572371796178>",
    ("q", 2): "<:q2:1573311234126909440>",
    ("q", 3): "<:q3:1573306687425880154>",
    ("q", 4): "<:q4:1573306747928445020>",
    ("q", 5): "<:q5:1573306791083646976>",
    ("q", 6): "<:q6:1573306838106112120>",
    ("q", 7): "<:q7:1573306889347928084>",
    ("q", 8): "<:q8:1573306947950616666>",
    ("q", 9): "<:q9:1573307010114650272>",
    ("q", 10): "<:q10:1573307074467729490>",
    ("q", 11): "<:q11:1573307125554483232>",
    ("q", 12): "<:q12:1573307177538551818>",
    ("q", 13): "<:q13:1573307197281140796>",
    ("d", 1): "<:d1:1573307226851123200>",
    ("d", 2): "<:d2:1573307256320295093>",
    ("d", 3): "<:d3:1573307278390595644>",
    ("d", 4): "<:d4:1573307314524651550>",
    ("d", 5): "<:d5:1573307510272823366>",
    ("d", 6): "<:d6:1573307556506378321>",
    ("d", 7): "<:d7:1573307593278095360>",
    ("d", 8): "<:d8:1573307633065140285>",
    ("d", 9): "<:d9:1573307668293099663>",
    ("d", 10): "<:d10:1573307710038876230>",
    ("d", 11): "<:d11:1573307736949792819>",
    ("d", 12): "<:d12:1573307758416236595>",
    ("d", 13): "<:d13:1573307802070286357>",
    ("h", 1): "<:h1:1573307852641009775>",
    ("h", 2): "<:h2:1573307891165823046>",
    ("h", 3): "<:h3:1573307936812306492>",
    ("h", 4): "<:h4:1573307982782013550>",
    ("h", 5): "<:h5:1573308007490781245>",
    ("h", 6): "<:h6:1573308050717020250>",
    ("h", 7): "<:h7:1573308077074284645>",
    ("h", 8): "<:h8:1573308111828033717>",
    ("h", 9): "<:h9:1573308130127904888>",
    ("h", 10): "<:h10:1573308159081185320>",
    ("h", 11): "<:h11:1573308191679184906>",
    ("h", 12): "<:h12:1573309679826763959>",
    ("h", 13): "<:h13:1573309699334344754>",
    ("back", 0): "<:back:1573309763108864010>",
    ("joker", 0): "<:jk:1573309728816242791>",
}

def get_card_emoji(suit, value):
    """登録済みの54個のカスタム絵文字からカード表示を取得する。"""
    if suit in ("back", "joker"):
        return USER_CARD_EMOJIS.get((suit, 0))
    value_map = {"A": 1, "J": 11, "Q": 12, "K": 13}
    try:
        rank = value_map.get(str(value).upper(), int(value) if str(value).isdigit() else None)
    except (TypeError, ValueError):
        rank = None
    suit_map = {
        "spade": "s",
        "club": "q",
        "diamond": "d",
        "heart": "h",
        "s": "s",
        "q": "q",
        "d": "d",
        "h": "h",
    }
    emoji_suit = suit_map.get(str(suit).lower())
    if emoji_suit is None or rank is None:
        return None
    return USER_CARD_EMOJIS.get((emoji_suit, rank))


def prepare_bj_emoji_image(path):
    """カード全体を切らずに透明背景の128x128絵文字画像へ収める。"""
    if not os.path.exists(path):
        raise FileNotFoundError(f"カード画像が見つかりません: {path}")

    with Image.open(path) as source:
        card = source.convert("RGBA")
        resampling = getattr(Image, "Resampling", Image)
        card.thumbnail((112, 112), resampling.LANCZOS)
        # 余白は完全な透明にし、カード画像の見た目はそのまま残す。
        canvas = Image.new("RGBA", (128, 128), (0, 0, 0, 0))
        x = (128 - card.width) // 2
        y = (128 - card.height) // 2
        canvas.alpha_composite(card, (x, y))
        buffer = BytesIO()
        canvas.save(buffer, format="PNG", optimize=True)
        return buffer.getvalue()


@app_commands.guilds(
    discord.Object(id=1573260159403294793),
    discord.Object(id=1573260415474073660),
)
@bot.tree.command(
    name="bj-emoji-register",
    description="ブラックジャックのカード絵文字54個を2つのサーバーに登録する（一度だけ）",
)
async def register_bj_emojis(interaction: discord.Interaction):
    if interaction.guild is None or interaction.guild.id not in BJ_EMOJI_GUILD_SPLITS:
        await interaction.response.send_message(
            "このコマンドは指定された2つのサーバーでのみ使えます。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)

    target_guilds = {}
    prepared = {}
    try:
        # 登録前に両サーバーの権限・空き枠・全画像をまとめて確認する
        for guild_id, file_numbers in BJ_EMOJI_GUILD_SPLITS.items():
            guild = bot.get_guild(guild_id)
            if guild is None:
                raise RuntimeError(f"Botがサーバー {guild_id} に参加していません。")

            bot_member = guild.get_member(bot.user.id) if bot.user else None
            if bot_member is None or not bot_member.guild_permissions.manage_emojis_and_stickers:
                raise RuntimeError(
                    f"サーバー {guild_id} でBotに「絵文字とスタンプの管理」権限がありません。"
                )

            wanted_names = {f"bj_{number}" for number in file_numbers}
            existing = {
                emoji.name: emoji
                for emoji in guild.emojis
                if emoji.name in wanted_names
            }
            missing = [
                number for number in file_numbers
                if f"bj_{number}" not in existing
            ]
            available = guild.emoji_limit - len(guild.emojis)
            if len(missing) > available:
                raise RuntimeError(
                    f"サーバー {guild_id} の空き枠不足。必要: {len(missing)}個 / 空き: {available}個"
                )

            target_guilds[guild_id] = (guild, existing)
            for number in file_numbers:
                prepared[number] = prepare_bj_emoji_image(
                    f"cards/IMG_{number:04d}.png"
                )

    except Exception as error:
        await interaction.edit_original_response(
            content=f"登録前チェックで停止したよ。\n{error}"
        )
        return

    new_map = dict(bj_emoji_map)
    completed = 0
    failed = []
    total = sum(len(numbers) for numbers in BJ_EMOJI_GUILD_SPLITS.values())

    for guild_id, file_numbers in BJ_EMOJI_GUILD_SPLITS.items():
        guild, existing = target_guilds[guild_id]
        for number in file_numbers:
            name = f"bj_{number}"
            emoji = existing.get(name)

            if emoji is None:
                # 一時的なDiscord側エラーだけ最大3回まで再試行する。
                for attempt in range(3):
                    try:
                        emoji = await guild.create_custom_emoji(
                            name=name,
                            image=prepared[number],
                            reason="ブラックジャック用カード絵文字の一括登録",
                        )
                        break
                    except discord.HTTPException as error:
                        if error.status not in (500, 502, 503, 504) or attempt == 2:
                            failed.append(f"{name}: {error}")
                            break
                        await asyncio.sleep(1.5 * (attempt + 1))
                    except Exception as error:
                        failed.append(f"{name}: {error}")
                        break

            if emoji is not None:
                new_map[str(number)] = {
                    "guild_id": guild_id,
                    "id": emoji.id,
                    "name": emoji.name,
                }
                completed += 1

            # 3個ごとに進捗を更新。大量の編集リクエストも避ける。
            if completed % 3 == 0 or completed == total or (number == list(file_numbers)[-1]):
                status = f"絵文字登録中：{completed}/{total}個"
                if failed:
                    status += f"\n失敗：{len(failed)}個（最後まで続けるよ）"
                try:
                    await interaction.edit_original_response(content=status)
                except discord.HTTPException:
                    pass

        # サーバーごとに途中経過を保存し、失敗時も成功分を失わない
        save_json(BJ_EMOJI_MAP_FILE, new_map)

    bj_emoji_map.clear()
    bj_emoji_map.update(new_map)

    if not failed and completed == total:
        save_json(BJ_EMOJI_DONE_FILE, True)
        bj_emoji_registration_done = True
        # スラッシュコマンドは起動時のグローバル同期に一本化。ここでは再同期しない。
        await interaction.edit_original_response(
            content=(
                f"登録完了！ {completed}/{total}個\n"
                "サーバー①：27個\nサーバー②：27個"
            )
        )
    else:
        save_json(BJ_EMOJI_DONE_FILE, False)
        bj_emoji_registration_done = False
        detail = "\n".join(failed[:12])
        await interaction.edit_original_response(
            content=(
                f"登録処理終了：成功 {completed}/{total}個、失敗 {len(failed)}個。\n"
                "成功したIDは保存済み。もう一度コマンドを実行すると、残りだけ登録するよ。\n"
                + detail
            )[:1900]
        )


@app_commands.guilds(
    discord.Object(id=1573260159403294793),
    discord.Object(id=1573260415474073660),
)
@bot.tree.command(
    name="bj-emoji-delete",
    description="ブラックジャック用のカード絵文字54個を両サーバーから削除する",
)
async def delete_bj_emojis(interaction: discord.Interaction):
    if interaction.guild is None or interaction.guild.id not in BJ_EMOJI_GUILD_SPLITS:
        await interaction.response.send_message(
            "このコマンドは指定された2つのサーバーでのみ使えます。",
            ephemeral=True,
        )
        return

    if interaction.user.id != OWNER_USER_ID:
        await interaction.response.send_message(
            "この操作はBot所有者だけが実行できます。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    deleted = 0
    errors = []

    for guild_id, file_numbers in BJ_EMOJI_GUILD_SPLITS.items():
        guild = bot.get_guild(guild_id)
        if guild is None:
            errors.append(f"サーバー {guild_id}: Botが参加していません")
            continue

        bot_member = guild.get_member(bot.user.id) if bot.user else None
        if bot_member is None or not bot_member.guild_permissions.manage_emojis_and_stickers:
            errors.append(f"サーバー {guild_id}: Botに絵文字管理権限がありません")
            continue

        target_names = {f"bj_{number}" for number in file_numbers}
        for emoji in list(guild.emojis):
            if emoji.name not in target_names:
                continue
            try:
                await emoji.delete(reason="ブラックジャックカード絵文字の透明背景版へ入れ替え")
                deleted += 1
            except Exception as error:
                errors.append(f"{guild.name}/{emoji.name}: {error}")

    # 登録済みIDを破棄し、透明背景版を再登録できる状態に戻す
    new_map = {
        key: value for key, value in bj_emoji_map.items()
        if not (str(key).isdigit() and 625 <= int(key) <= 678)
    }
    save_json(BJ_EMOJI_MAP_FILE, new_map)
    bj_emoji_map.clear()
    bj_emoji_map.update(new_map)
    save_json(BJ_EMOJI_DONE_FILE, False)
    bj_emoji_registration_done = False

    result = f"削除した絵文字: {deleted}/54個"
    if errors:
        result += "\n一部削除できなかったよ:\n" + "\n".join(errors[:8])
    else:
        result += "\n54個の登録枠を空けたよ。次に /bj-emoji-register を実行してね。"
    await interaction.followup.send(result[:1900], ephemeral=True)


# ==========================================
# 横並び画像作成
# ==========================================

def merge_horizontal(image_paths):

    try:

        if not image_paths:
            return None

        images = []

        for path in image_paths:

            if not os.path.exists(path):
                print(f"[BJ IMAGE ERROR] File not found: {path}")
                return None

            with Image.open(path) as source:
                images.append(source.convert("RGBA"))

        h = max(img.height for img in images)

        resized_images = []

        for img in images:

            if img.height != h:
                new_width = int(img.width * h / img.height)
                img = img.resize((new_width, h))

            resized_images.append(img)

        total_width = sum(img.width for img in resized_images)

        merged_img = Image.new(
            "RGBA",
            (total_width, h),
            (0, 0, 0, 0)
        )

        x_offset = 0

        for img in resized_images:

            merged_img.paste(
                img,
                (x_offset, 0),
                img
            )

            x_offset += img.width

        return merged_img

    except Exception as e:

        print(f"[BJ HORIZONTAL ERROR] {e}")
        return None


# ==========================================
# 上下合体画像作成
# ==========================================

def create_bj_table_image(
    dealer_paths,
    player_paths,
    output_path
):

    try:

        img_dealer = merge_horizontal(dealer_paths)
        img_player = merge_horizontal(player_paths)

        if img_dealer is None or img_player is None:
            return None

        max_width = max(
            img_dealer.width,
            img_player.width
        )

        total_height = (
            img_dealer.height +
            img_player.height
        )

        table_img = Image.new(
            "RGBA",
            (max_width, total_height),
            (0, 0, 0, 0)
        )

        d_x = (max_width - img_dealer.width) // 2
        p_x = (max_width - img_player.width) // 2

        table_img.paste(
            img_dealer,
            (d_x, 0),
            img_dealer
        )

        table_img.paste(
            img_player,
            (p_x, img_dealer.height),
            img_player
        )

        os.makedirs("cards", exist_ok=True)

        # カード全体を従来表示の約1/3に縮小。背景は透明のまま維持する。
        display_size = (
            max(1, table_img.width // 3),
            max(1, table_img.height // 3),
        )
        table_img = table_img.resize(display_size, Image.Resampling.LANCZOS)

        table_img.save(output_path)

        return output_path

    except Exception as e:

        print(f"[BJ TABLE ERROR] {e}")
        return None


# ==========================================
# 手札合計計算
# ==========================================

def calculate_hand(hand):

    score = 0
    aces = 0

    for card in hand:

        val = card["val"]

        if val in ["J", "Q", "K"]:
            score += 10

        elif val == "A":
            score += 11
            aces += 1

        else:
            score += int(val)

    while score > 21 and aces > 0:
        score -= 10
        aces -= 1

    return score


# ==========================================
# ブラックジャック判定
# ==========================================

def is_blackjack(hand):

    if len(hand) != 2:
        return False

    values = [card["val"] for card in hand]

    has_ace = "A" in values

    has_ten = any(
        val in ["10", "J", "Q", "K"]
        for val in values
    )

    return has_ace and has_ten


# ==========================================
# ブラックジャック画面
# ==========================================

class BlackjackView(discord.ui.View):

    def __init__(
        self,
        ctx,
        deck,
        player_hand,
        dealer_hand,
        bet
    ):

        super().__init__(timeout=BJ_TIMEOUT)

        self.ctx = ctx
        self.deck = deck

        self.player_hand = player_hand
        self.dealer_hand = dealer_hand

        # 元の賭け金
        self.original_bet = bet

        # 現在の合計賭け金
        self.bet = bet

        self.message = None
        self.lock = asyncio.Lock()

        self.game_over = False
        self.settled = False

        self.user_id = ctx.author.id

        # ダブルダウン使用済みか
        self.doubled_down = False

        # 最初の2枚の状態でのみ使用可能
        self.can_double_down = True

        # ログ二重送信防止
        self.log_sent = False

        self.image_path = f"cards/bj_table_{id(self)}.png"
        game_settings = get_server_settings(ctx.guild.id if ctx.guild else None)
        self.card_mode = game_settings.get("bj_card_mode", "emoji")

    # --------------------------------------
    # 勝敗決済
    # --------------------------------------

    def settle_game(self, outcome):

        if self.settled:
            return 0, 0

        if outcome == "bj":

            # ブラックジャック：2.5倍返却
            returned = self.bet * 5 // 2

        elif outcome == "win":

            # 通常勝利：2倍返却
            returned = self.bet * 2

        elif outcome == "push":

            # 引き分け：全額返却
            returned = self.bet

        else:

            # 敗北：返却なし
            returned = 0

        profit = returned - self.bet

        # 残高更新
        current_score = get_score(self.user_id)

        set_score(
            self.user_id,
            current_score + returned
        )

        # 残高更新成功後に決済済みにする
        self.settled = True

        active_blackjack_users.discard(self.user_id)

        return profit, returned

    # --------------------------------------
    # ゲーム終了処理
    # --------------------------------------

    def finish_game(self, result, outcome):

        if self.game_over:
            return

        profit, returned = self.settle_game(outcome)

        self.game_over = True

        self.can_double_down = False

        for child in self.children:
            child.disabled = True

        if outcome in ["win", "bj"]:
            color = discord.Color.green()

        elif outcome == "lose":
            color = discord.Color.red()

        else:
            color = discord.Color.light_grey()

        self.final_profit = profit
        self.final_returned = returned

        self.final_result = result
        self.final_color = color

    # --------------------------------------
    # 終了ログ送信
    # --------------------------------------

    async def send_bj_log(self):

        # 未決済・送信済みなら何もしない
        if self.log_sent or not self.settled:
            return

        self.log_sent = True

        try:

            channel = bot.get_channel(LOG_CHANNEL_ID)

            if channel is None:
                channel = await bot.fetch_channel(LOG_CHANNEL_ID)

            # プレイヤーの手札
            player_cards = ", ".join(
                f"{card['suit'].upper()} {card['val']}"
                for card in self.player_hand
            )

            # ディーラーの手札
            dealer_cards = ", ".join(
                f"{card['suit'].upper()} {card['val']}"
                for card in self.dealer_hand
            )

            hand_text = (
                f"**プレイヤー：** {player_cards} "
                f"({calculate_hand(self.player_hand)})\n"
                f"**ディーラー：** {dealer_cards} "
                f"({calculate_hand(self.dealer_hand)})"
            )

            # 決済後の残高
            score = get_score(self.user_id)

            embed = discord.Embed(
                title="🃏 ブラックジャック終了ログ",
                color=self.final_color
            )

            embed.add_field(
                name="ログ名",
                value=self.ctx.author.display_name,
                inline=False
            )

            embed.add_field(
                name="手札",
                value=hand_text,
                inline=False
            )

            embed.add_field(
                name="利益",
                value=bj_money_change(self.final_profit),
                inline=True
            )

            embed.add_field(
                name="返却",
                value=bj_money(self.final_returned),
                inline=True
            )

            embed.add_field(
                name="残高",
                value=bj_money(score),
                inline=True
            )

            if self.ctx.guild is not None:
                embed.add_field(
                    name="プレイしたサーバー",
                    value=f"{self.ctx.guild.name} (ID: {self.ctx.guild.id})",
                    inline=False,
                )

            await channel.send(embed=embed)

            # 勝利時は全ゲーム共通のCasino Win Logにも記録する。
            if self.final_profit > 0:
                await send_win_log(
                    self.ctx.guild,
                    self.ctx.author,
                    "BLACKJACK",
                    self.final_profit,
                    self.final_returned,
                    self.bet,
                    f"結果: {self.final_result}",
                )

        except Exception as e:

            print(f"[BJ LOG ERROR] {e}")

    # --------------------------------------
    # 山札確認
    # --------------------------------------

    def check_deck(self):

        if not self.deck:
            raise RuntimeError("山札がなくなりました。")

    # --------------------------------------
    # 操作できる人を制限
    # --------------------------------------

    async def interaction_check(self, interaction):

        if interaction.user.id == self.user_id:
            return True

        await interaction.response.send_message(
            "You cannot control another player's game.",
            ephemeral=True
        )

        return False

    # --------------------------------------
    # ディーラーの勝負処理
    # --------------------------------------

    def resolve_dealer(self):

        while calculate_hand(self.dealer_hand) < 17:

            self.check_deck()

            self.dealer_hand.append(
                self.deck.pop()
            )

        p_score = calculate_hand(self.player_hand)
        d_score = calculate_hand(self.dealer_hand)

        if d_score > 21:

            result = "DEALER BUSTS — YOU WIN! 🎉"
            outcome = "win"

        elif p_score > d_score:

            result = "YOU WIN! 🏆"
            outcome = "win"

        elif p_score < d_score:

            result = "YOU LOSE 😢"
            outcome = "lose"

        else:

            result = "PUSH 🤝"
            outcome = "push"

        self.finish_game(result, outcome)

    # --------------------------------------
    # 操作エラー表示
    # --------------------------------------

    async def send_error(self, interaction, message):

        try:

            await interaction.followup.send(
                message,
                ephemeral=True
            )

        except discord.HTTPException:
            pass

    # --------------------------------------
    # タイムアウト
    # --------------------------------------

    async def on_timeout(self):

        async with self.lock:

            if self.game_over:
                return

            self.finish_game(
                "TIMEOUT — BET FORFEITED",
                "lose"
            )

            # 終了ログ
            await self.send_bj_log()

            embed, files = self.create_embed_and_files(
                game_over=True
            )

            if self.message:

                try:

                    await self.message.edit(
                        embed=embed,
                        attachments=files,
                        view=self
                    )

                except discord.HTTPException as e:

                    print(f"[BJ TIMEOUT ERROR] {e}")

            self.stop()

    # ======================================
    # ヒット
    # ======================================

    @discord.ui.button(
        label="HIT",
        style=discord.ButtonStyle.green
    )
    async def hit(
        self,        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.defer()

        async with self.lock:

            if self.game_over:

                await self.send_error(
                    interaction,
                    "This game has ended."
                )
                return

            try:

                # ヒットしたらダブルダウン不可
                self.can_double_down = False
                self.double_down.disabled = True

                self.check_deck()

                self.player_hand.append(
                    self.deck.pop()
                )

                p_score = calculate_hand(
                    self.player_hand
                )

                if p_score > 21:

                    self.finish_game(
                        "BUST — YOU LOSE 😭",
                        "lose"
                    )

                # ゲーム終了時だけログ送信
                if self.game_over:
                    await self.send_bj_log()

                embed, files = self.create_embed_and_files(
                    game_over=self.game_over
                )

                await interaction.edit_original_response(
                    embed=embed,
                    attachments=files,
                    view=self
                )

                if self.game_over:
                    self.stop()

            except Exception as e:

                print(f"[BJ HIT ERROR] {e}")

                await self.send_error(
                    interaction,
                    "An error occurred."
                )

    # ======================================
    # スタンド    # ======================================

    @discord.ui.button(
        label="STAND",
        style=discord.ButtonStyle.blurple
    )
    async def stand(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.defer()

        async with self.lock:

            if self.game_over:

                await self.send_error(
                    interaction,
                    "This game has ended."
                )
                return

            try:

                # スタンドしたらダブルダウン不可
                self.can_double_down = False
                self.double_down.disabled = True

                self.resolve_dealer()

                # 終了ログ
                await self.send_bj_log()

                embed, files = self.create_embed_and_files(
                    game_over=True
                )

                await interaction.edit_original_response(
                    embed=embed,
                    attachments=files,
                    view=self
                )

                self.stop()

            except Exception as e:

                print(f"[BJ STAND ERROR] {e}")

                await self.send_error(
                    interaction,
                    "An error occurred."
                )

    # ======================================
    # ダブルダウン
    # ======================================

    @discord.ui.button(
        label="DOUBLE",
        style=discord.ButtonStyle.red
    )
    async def double_down(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button
    ):

        await interaction.response.defer()

        async with self.lock:

            if self.game_over:

                await self.send_error(
                    interaction,
                    "This game has ended."
                )
                return

            # 使用済みなら拒否
            if self.doubled_down or not self.can_double_down:

                button.disabled = True

                await self.send_error(
                    interaction,
                    "Double is not available."
                )
                return

            try:

                # 追加で必要な金額
                additional_bet = self.original_bet

                current_score = get_score(self.user_id)

                # 残高確認
                if current_score < additional_bet:

                    await self.send_error(
                        interaction,
                        f"Insufficient balance.\n"
                        f"Additional amount required: {bj_money(additional_bet)}\n"
                        f"Current balance: {bj_money(current_score)}"
                    )
                    return

                # ==================================
                # 二重使用防止
                # ==================================

                self.doubled_down = True
                self.can_double_down = False

                # 即座にボタン無効化
                button.disabled = True

                # ヒット・スタンドも無効化
                self.hit.disabled = True
                self.stand.disabled = True

                # ==================================
                # 追加賭け金徴収
                # ==================================

                set_score(
                    self.user_id,
                    current_score - additional_bet
                )

                # 合計賭け金を2倍にする
                self.bet += additional_bet

                # ==================================
                # カードを1枚だけ引く
                # ==================================

                self.check_deck()

                self.player_hand.append(
                    self.deck.pop()
                )

                p_score = calculate_hand(
                    self.player_hand
                )

                # ==================================
                # 自動勝負
                # ==================================

                if p_score > 21:

                    self.finish_game(
                        "DOUBLE BUST — YOU LOSE 😭",
                        "lose"
                    )

                else:

                    self.resolve_dealer()

                # 終了ログ
                await self.send_bj_log()

                embed, files = self.create_embed_and_files(
                    game_over=True
                )

                await interaction.edit_original_response(
                    embed=embed,
                    attachments=files,
                    view=self
                )

                self.stop()

            except Exception as e:

                print(f"[BJ DOUBLE DOWN ERROR] {e}")

                await self.send_error(
                    interaction,
                    "ダブルダウンの処理中にエラーが発生しました。"
                )

    # ======================================
    # Embed・画像作成
    # ======================================

    def create_embed_and_files(self, game_over=False):

        color = (
            self.final_color
            if game_over and self.settled
            else discord.Color.gold()
        )

        embed = discord.Embed(
            title="🃏 BLACKJACK",
            color=color
        )

        p_score = calculate_hand(self.player_hand)
        d_score = calculate_hand(self.dealer_hand)

        # ----------------------------------
        # ディーラー・プレイヤーのカード表示
        # ----------------------------------

        if game_over:
            dealer_text = f"HAND (TOTAL: {d_score})"
            dealer_cards = list(self.dealer_hand)
        else:
            dealer_text = "HAND (2ND CARD HIDDEN)"
            dealer_cards = [self.dealer_hand[0]]

        if self.card_mode == "photo":
            dealer_paths = [
                get_card_image_path(card["suit"], card["val"])
                for card in dealer_cards
            ]
            if not game_over:
                dealer_paths.append(get_card_image_path("back", 0))
            player_paths = [
                get_card_image_path(card["suit"], card["val"])
                for card in self.player_hand
            ]
            table_path = create_bj_table_image(
                dealer_paths,
                player_paths,
                self.image_path,
            )
            if table_path:
                files = [discord.File(table_path, filename="bj_cards.png")]
                embed.set_image(url="attachment://bj_cards.png")
            else:
                files = []
            d_cards_str = "写真を確認してね。"
            p_cards_str = "写真を確認してね。"
        else:
            dealer_emojis = [
                get_card_emoji(card["suit"], card["val"])
                or f"{card['suit'].upper()} {card['val']}"
                for card in dealer_cards
            ]
            if not game_over:
                dealer_emojis.append(get_card_emoji("back", 0) or "HIDDEN")
            d_cards_str = " ".join(dealer_emojis)

            player_emojis = [
                get_card_emoji(card["suit"], card["val"])
                or f"{card['suit'].upper()} {card['val']}"
                for card in self.player_hand
            ]
            p_cards_str = " ".join(player_emojis)
            files = []

        # ----------------------------------
        # 手札表示（見た目のみ：カードを大きな見出しにする）
        # ----------------------------------

        embed.description = (
            f"**DEALER {dealer_text}**\n"
            f"# {d_cards_str}\n\n"
            f"**PLAYER HAND (TOTAL: {p_score})**\n"
            f"# {p_cards_str}"
        )

        # ----------------------------------
        # 賭け金表示
        # ----------------------------------

        embed.add_field(
            name="💰 BET",
            value=bj_money(self.bet),
            inline=True
        )

        if self.doubled_down:

            embed.add_field(
                name="EXTRA BET",
                value=bj_money(self.original_bet),
                inline=True
            )

        # ----------------------------------
        # 終了後
        # ----------------------------------

        if game_over:

            embed.add_field(
                name="RESULT",
                value=self.final_result,
                inline=False
            )

            embed.add_field(
                name="📊 PROFIT",
                value=f"**{bj_money_change(self.final_profit)}**",
                inline=True
            )

            embed.add_field(
                name="💵 RETURN",
                value=f"**{bj_money(self.final_returned)}**",
                inline=True
            )

            embed.set_footer(
                text="BLACKJACK • GAME OVER"
            )

        else:

            embed.add_field(
                name="🎮 ACTIONS",
                value=(
                    "HIT: Draw a card\n"
                    "STAND: Keep your hand\n"
                    "DOUBLE: Double your bet and draw one card"
                ),
                inline=False
            )

        return embed, files


# ==========================================
# ブラックジャック開始コマンド
# ==========================================

@bot.command(name="bj")
async def blackjack(ctx, bet: int = None):

    user_id = ctx.author.id

    # --------------------------------------
    # 賭け金確認
    # --------------------------------------

    if bet is None:
        await ctx.send("使い方：`.bj 1000`")
        return

    # サーバーの設定（最低・最高賭け金）を取得
    settings = get_server_settings(ctx.guild.id)
    bet_limits = settings.get("bet_limits", {})
    bj_limit = bet_limits.get("bj", {"min": 0, "max": "inf"})
    
    min_bet = bj_limit.get("min", 0)
    max_bet = bj_limit.get("max", "inf")

    if bet < min_bet:
        await ctx.send(f"ブラックジャックの最低賭け金は **{bj_money(min_bet)}** です。")
        return

    if max_bet != "inf" and bet > max_bet:
        max_str = bj_money(max_bet)
        await ctx.send(f"ブラックジャックの最高賭け金は **{max_str}** までです。")
        return

    # --------------------------------------
    # 同時ゲーム防止
    # --------------------------------------

    if user_id in active_blackjack_users:

        await ctx.send(
            "既にブラックジャックをプレイ中です！"
        )
        return

    # --------------------------------------
    # 残高確認
    # --------------------------------------

    score = get_score(user_id)

    if score < bet:

        await ctx.send(
            f"Insufficient balance.\n"
            f"必要額：{bj_money(bet)}\n"
            f"現在の残高：{bj_money(score)}"
        )
        return

    # --------------------------------------
    # ゲーム開始
    # --------------------------------------

    active_blackjack_users.add(user_id)

    try:

        set_score(
            user_id,
            score - bet
        )

        # ----------------------------------
        # 山札作成
        # ----------------------------------

        suits = [
            "spade",
            "club",
            "diamond",
            "heart"
        ]

        values = [
            "A", "2", "3", "4", "5",
            "6", "7", "8", "9", "10",
            "J", "Q", "K"
        ]

        deck = [
            {"suit": s, "val": v}
            for s in suits
            for v in values
        ]

        random.shuffle(deck)

        # ----------------------------------
        # 初期手札
        # ----------------------------------

        player_hand = [
            deck.pop(),
            deck.pop()
        ]

        dealer_hand = [
            deck.pop(),
            deck.pop()
        ]

        # ----------------------------------
        # View作成
        # ----------------------------------

        view = BlackjackView(
            ctx,
            deck,
            player_hand,
            dealer_hand,
            bet
        )

        # ----------------------------------
        # 初期BJ判定
        # ----------------------------------

        player_bj = is_blackjack(player_hand)
        dealer_bj = is_blackjack(dealer_hand)

        if player_bj and dealer_bj:

            view.finish_game(
                "BOTH BLACKJACK — PUSH 🤝",
                "push"
            )

        elif player_bj:

            view.finish_game(
                "NATURAL BLACKJACK — YOU WIN! 🎉",
                "bj"
            )

        elif dealer_bj:

            view.finish_game(
                "DEALER BLACKJACK — YOU LOSE",
                "lose"
            )

        # ----------------------------------
        # Embed作成
        # ----------------------------------

        embed, files = view.create_embed_and_files(
            game_over=view.game_over
        )

        if files:

            view.message = await ctx.send(
                embed=embed,
                files=files,
                view=view
            )

        else:

            view.message = await ctx.send(
                embed=embed,
                view=view
            )

        # 初期ブラックジャックなどで即終了した場合
        if view.game_over:
            await view.send_bj_log()
            view.stop()

    except Exception as e:

        print(f"[BJ START ERROR] {type(e).__name__}: {e}")
        import traceback
        traceback.print_exc()

        # 開始失敗時の返金
        if 'view' not in locals() or not view.settled:

            try:

                current_score = get_score(user_id)

                set_score(
                    user_id,
                    current_score + bet
                )

            except Exception as refund_error:

                print(f"[BJ REFUND ERROR] {refund_error}")

            active_blackjack_users.discard(user_id)

        await ctx.send(
            "ブラックジャックの開始に失敗しました。"
        )
        
from PIL import Image, ImageDraw
import os

from PIL import Image, ImageDraw
import os

from PIL import Image, ImageDraw
import os

import os
import random
import asyncio
import math
from datetime import datetime, timezone
import discord
from PIL import Image, ImageDraw

# ==================================================
# 🎡 ルーレットゲーム（ボール位置・半径調整完了版）
# ==================================================

# ジャックポットのプール管理用関数
def get_jackpot_pool():
    if "pool" not in jackpot_data:
        jackpot_data["pool"] = 10000
        save_json(JACKPOT_FILE, jackpot_data)
    return int(jackpot_data["pool"])

def add_jackpot_pool(amount):
    current = get_jackpot_pool()
    jackpot_data["pool"] = current + int(amount)
    save_json(JACKPOT_FILE, jackpot_data)
    return jackpot_data["pool"]

def reset_jackpot_pool(amount=10000):
    jackpot_data["pool"] = int(amount)
    save_json(JACKPOT_FILE, jackpot_data)


# 各ベット位置の正確な座標マップ（ベット確認用のテーブル画像サイズ: 1070 × 607 用）
ROULETTE_COORDINATES = {
    # 色（ダイヤの位置）
    "red": (469, 119),
    "black": (600, 119),
    
    # 奇数・偶数・ハイロー・ダースなど（外側エリアの座標）
    "even": (300, 119),
    "odd": (700, 119),
    "1 to 18": (180, 119),
    "19 to 36": (820, 119),
    "1 to 12": (300, 550),
    "13 to 24": (535, 550),
    "25 to 36": (770, 550),
    
    # 0の位置
    0: (108, 294),
}

# 1〜36 の数字座標を辞書に一気にマージ
ROULETTE_COORDINATES.update({
    1: (174, 383),  2: (174, 295),  3: (174, 206),
    4: (240, 383),  5: (240, 295),  6: (240, 206),
    7: (306, 383),  8: (306, 295),  9: (306, 206),
    10: (372, 383), 11: (372, 295), 12: (372, 206),
    13: (437, 383), 14: (437, 295), 15: (437, 206),
    16: (503, 383), 17: (503, 295), 18: (503, 206),
    19: (568, 383), 20: (568, 295), 21: (568, 206),
    22: (634, 383), 23: (634, 295), 24: (634, 206),
    25: (700, 383), 26: (700, 295), 27: (700, 206),
    28: (765, 383), 29: (765, 295), 30: (765, 206),
    31: (831, 383), 32: (831, 295), 33: (831, 206),
    34: (897, 383), 35: (897, 295), 36: (897, 206),
})

# ヨーロピアンルーレットのホイール上の数字の並び順（時計回り）
WHEEL_NUMBERS = [
    0, 32, 15, 19, 4, 21, 2, 25, 17, 34, 6, 27, 13, 36, 11, 30, 8, 23, 
    10, 5, 24, 16, 33, 1, 20, 14, 31, 9, 22, 18, 29, 7, 28, 12, 35, 3, 26
]


def generate_roulette_table_image(target_key):
    """
    【ベット確認用】指定されたテーブル上の位置にチップを置いて画像を生成する
    """
    board_path = "cards/IMG_0715.jpeg"
    chip_path = "cards/IMG_0730.jpeg"
    
    if not os.path.exists(board_path) or not os.path.exists(chip_path):
        return None
        
    base_image = Image.open(board_path).convert("RGBA")
    
    chip_img = Image.open(chip_path).convert("RGBA")
    chip_size = 40
    chip_img = chip_img.resize((chip_size, chip_size), Image.Resampling.LANCZOS)
    
    mask = Image.new("L", (chip_size, chip_size), 0)
    draw = ImageDraw.Draw(mask)
    draw.ellipse((0, 0, chip_size, chip_size), fill=255)
    
    rounded_chip = Image.new("RGBA", (chip_size, chip_size))
    rounded_chip.paste(chip_img, (0, 0), mask=mask)
    
    target_clean = str(target_key).strip().lower()
    
    if target_clean.isdigit():
        lookup_key = int(target_clean)
    else:
        lookup_key = target_clean
    
    if lookup_key in ROULETTE_COORDINATES:
        x, y = ROULETTE_COORDINATES[lookup_key]
        paste_x = x - chip_size // 2
        paste_y = y - chip_size // 2
        base_image.paste(rounded_chip, (paste_x, paste_y), mask=rounded_chip)
        
    output_path = "cards/current_roulette_board.png"
    os.makedirs("cards", exist_ok=True)
    base_image.save(output_path)
    
    return output_path


def remove_ball_background(ball_path, output_path="cards/transparent_ball.png"):
    """
    金色のボール画像（IMG_0751.jpeg）の白い背景を透明にして保存する
    """
    if not os.path.exists(ball_path):
        return None
        
    img = Image.open(ball_path).convert("RGBA")
    datas = img.getdata()
    
    new_data = []
    for item in datas:
        if item[0] > 220 and item[1] > 220 and item[2] > 220:
            new_data.append((255, 255, 255, 0))
        else:
            new_data.append(item)
            
    img.putdata(new_data)
    os.makedirs(os.path.dirname(output_path), exist_ok=True)
    img.save(output_path, "PNG")
    return output_path


def generate_wheel_result_image(landed_number):
    """
    【結果発表用】円形ホイール（IMG_0734.jpeg）の白背景を透過し、赤黒数字の帯の上にボールを置く
    """
    wheel_path = "cards/IMG_0734.jpeg" 
    raw_ball_path = "cards/IMG_0751.jpeg"      
    
    ball_path = remove_ball_background(raw_ball_path, "cards/transparent_ball.png")
    
    if not os.path.exists(wheel_path) or not ball_path:
        return None

    base_image = Image.open(wheel_path).convert("RGBA")
    
    # ホイール側の白背景を透明化
    datas = base_image.getdata()
    new_data = []
    for item in datas:
        if item[0] > 220 and item[1] > 220 and item[2] > 220:
            new_data.append((255, 255, 255, 0))
        else:
            new_data.append(item)
    base_image.putdata(new_data)

    width, height = base_image.size
    center_x = width / 2
    center_y = height / 2
    
    # ▼【調整】赤黒数字の帯の位置に合うように半径を外側（0.42）に広げました
    radius = min(width, height) * 0.24  
    
    try:
        index = WHEEL_NUMBERS.index(int(landed_number))
    except ValueError:
        return None
        
    angle_deg = (index * (360 / len(WHEEL_NUMBERS))) - 90
    angle_rad = math.radians(angle_deg)
    
    ball_x = center_x + radius * math.cos(angle_rad)
    ball_y = center_y + radius * math.sin(angle_rad)
    
    ball_img = Image.open(ball_path).convert("RGBA")
    
    # ボールのサイズ（全体の約5.5%）
    ball_size = int(min(width, height) * 0.04)  
    ball_img = ball_img.resize((ball_size, ball_size), Image.Resampling.LANCZOS)
    
    paste_x = int(ball_x - ball_size / 2)
    paste_y = int(ball_y - ball_size / 2)
    base_image.paste(ball_img, (paste_x, paste_y), mask=ball_img)
    
    output_path = "cards/current_wheel_result.png"
    os.makedirs("cards", exist_ok=True)
    base_image.save(output_path)
    
    return output_path


ROULETTE_RED = {1, 3, 5, 7, 9, 12, 14, 16, 18, 19, 21, 23, 25, 27, 30, 32, 34, 36}
ROULETTE_BLACK = {2, 4, 6, 8, 10, 11, 13, 15, 17, 20, 22, 24, 26, 28, 29, 31, 33, 35}


# 1. ベット確認用のボタン View
class RouletteConfirmView(discord.ui.View):
    def __init__(self, ctx, bet, target_clean, target_raw):
        super().__init__(timeout=60)
        self.ctx = ctx
        self.bet = bet
        self.target_clean = target_clean
        self.target_raw = target_raw
        self.confirmed = False
        self.message = None

    @discord.ui.button(label="確認（ルーレット開始）", style=discord.ButtonStyle.green, emoji="🎡")
    async def confirm_button(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != self.ctx.author.id:
            await interaction.response.send_message("他の人のゲームのボタンは押せないよ！", ephemeral=True)
            return

        if self.confirmed:
            return
        self.confirmed = True

        for child in self.children:
            child.disabled = True

        await interaction.response.edit_message(content="🎡 ルーレットを回転中...", embed=None, view=self, attachments=[])
        await execute_roulette_game(self.ctx, interaction.message, self.bet, self.target_clean, self.target_raw)

    async def on_timeout(self):
        if not self.confirmed:
            for child in self.children:
                child.disabled = True
            if self.message:
                try:
                    await self.message.edit(content="⏰ 時間切れでキャンセルされたよ。", view=self, attachments=[])
                except:
                    pass


# 2. ルーレットのメイン処理（ボタン押下後）
async def execute_roulette_game(ctx, message, bet, target_clean, target_raw):
    current_score = get_score(ctx.author.id)
    if bet > current_score:
        await message.edit(content=f"残高が足りないよ！\n残高：**{money(current_score)}**", view=None)
        return

    set_score(ctx.author.id, current_score - bet)

    landed_number = random.randint(0, 36)
    if landed_number == 0:
        landed_color = "green"
        color_emoji = "🟢"
    elif landed_number in ROULETTE_RED:
        landed_color = "red"
        color_emoji = "🔴"
    else:
        landed_color = "black"
        color_emoji = "⚫"

    bet_type = None
    bet_value = None

    if target_clean.isdigit():
        num = int(target_clean)
        if 0 <= num <= 36:
            bet_type = "number"
            bet_value = num
    elif target_clean in ["red", "赤"]:
        bet_type = "color"
        bet_value = "red"
    elif target_clean in ["black", "黒"]:
        bet_type = "color"
        bet_value = "black"
    elif target_clean in ["odd", "奇数"]:
        bet_type = "even_odd"
        bet_value = "odd"
    elif target_clean in ["even", "偶数"]:
        bet_type = "even_odd"
        bet_value = "even"
    elif target_clean in ["1 to 18", "19 to 36"]:
        bet_type = "high_low"
        bet_value = target_clean
    elif target_clean in ["1 to 12", "13 to 24", "25 to 36"]:
        bet_type = "dozen"
        bet_value = target_clean

    won = False
    multiplier = 0

    if bet_type == "number" and bet_value == landed_number:
        won = True
        multiplier = 36
    elif bet_type == "color" and bet_value == landed_color:
        won = True
        multiplier = 2
    elif bet_type == "even_odd" and landed_number != 0:
        if bet_value == "odd" and landed_number % 2 != 0:
            won = True
            multiplier = 2
        elif bet_value == "even" and landed_number % 2 == 0:
            won = True
            multiplier = 2
    elif bet_type == "high_low" and landed_number != 0:
        if bet_value == "1 to 18" and 1 <= landed_number <= 18:
            won = True
            multiplier = 2
        elif bet_value == "19 to 36" and 19 <= landed_number <= 36:
            won = True
            multiplier = 2
    elif bet_type == "dozen" and landed_number != 0:
        if bet_value == "1 to 12" and 1 <= landed_number <= 12:
            won = True
            multiplier = 3
        elif bet_value == "13 to 24" and 13 <= landed_number <= 24:
            won = True
            multiplier = 3
        elif bet_value == "25 to 36" and 25 <= landed_number <= 36:
            won = True
            multiplier = 3

    payout = bet * multiplier if won else 0
    profit = payout - bet
    new_score = (current_score - bet) + payout
    set_score(ctx.author.id, new_score)

    transfer_to_house(
        player_id=ctx.author.id,
        profit=profit,
        guild_id=ctx.guild.id if ctx.guild else None,
        game="roulette",
    )

    # 🔄 回転中のGIF演出（IMG_0745.gif を使用）
    spinning_gif_path = "cards/IMG_0745.gif"
    if os.path.exists(spinning_gif_path):
        try:
            await message.edit(
                content=None,
                embed=discord.Embed(title="🎡 ルーレット回転中...").set_image(url="attachment://spin.gif"),
                attachments=[discord.File(spinning_gif_path, filename="spin.gif")]
            )
        except:
            pass
    
    # ⏱️ 1.5秒間回転させる
    await asyncio.sleep(1.5)

    # 🎯【結果発表】円形ホイールの赤黒数字帯の上にボールを置いた画像を生成
    board_image_path = generate_wheel_result_image(landed_number)
    files = []
    if board_image_path and os.path.exists(board_image_path):
        files.append(discord.File(board_image_path, filename="roulette_result.png"))

    color = discord.Color.green() if won else discord.Color.red()
    result_text = f"🎉 **当たり！ 配当: {money(payout)}**" if won else "💸 **ハズレ…**"

    embed = discord.Embed(
        title="🎰 ルーレット結果",
        description=(
            f"プレイヤー：{ctx.author.mention}\n"
            f"賭けた内容：`{target_raw}` ({money(bet)})\n\n"
            f"🎯 出目：**{color_emoji} {landed_number}**\n\n"
            f"{result_text}\n"
            f"収支：**{money_change(profit)}**\n"
            f"残高：**{money(new_score)}**"
        ),
        color=color,
    )
    
    if files:
        embed.set_image(url="attachment://roulette_result.png")

    await message.edit(content=None, embed=embed, attachments=files if files else [], view=None)

    record_coin({
        "type": "roulette",
        "timestamp": datetime.now(timezone.utc).timestamp(),
        "guild_id": ctx.guild.id if ctx.guild else None,
        "user_id": ctx.author.id,
        "username": str(ctx.author),
        "bet": bet,
        "target": target_raw,
        "landed": f"{color_emoji}{landed_number}",
        "won": won,
        "payout": payout,
        "profit": profit,
        "balance": new_score,
    })

    if ctx.guild is not None:
        await send_coin_log(
            ctx.guild,
            discord.Embed(
                title="🎰 ルーレットログ",
                description=(                    f"ユーザー：{ctx.author.mention} (`{ctx.author.id}`)\n"
                    f"賭け金：**{money(bet)}** | 賭け先：`{target_raw}`\n"
                    f"結果：{color_emoji} **{landed_number}** ({'当たり' if won else 'ハズレ'})\n"
                    f"配当：**{money(payout)}** | 収支：**{money_change(profit)}**\n"
                    f"残高：**{money(new_score)}**"
                ),
                color=color,
            ),
        )
        if profit > 0:
            await send_win_log(ctx.guild, ctx.author, "ルーレット", profit, payout, bet, f"出目: {color_emoji} {landed_number}")


# 3. ルーレットコマンド本体（ベット確認画面 ＋ チップ配置画像表示）
@bot.command(name="roulette", aliases=["r", "ルーレット"])
async def roulette_command(ctx, bet_text: str = None, target: str = None):
    if ctx.guild is None:
        await ctx.reply("このコマンドはサーバー内で使ってね。", mention_author=False)
        return

    if bet_text is None or target is None:
        await ctx.reply(
            "【ルーレットの使い方】\n"
            "`.r <賭け金> <賭ける対象>`\n\n"
            "**賭け方の種類:**\n"
            "・数字（0〜36）: 例 `.r 100 7` （配当 36倍）\n"
            "・色（red / black / 赤 / 黒）: 例 `.r 100 red` （配当 2倍）\n"
            "・奇数/偶数（odd / even / 奇数 / 偶数）: 例 `.r 100 even` （配当 2倍）",
            mention_author=False,
        )
        return

    bet = resolve_bet(ctx.author.id, bet_text)
    if bet is None or bet <= 0:
        await ctx.reply("賭け金は正の数字か `all` で指定してね。", mention_author=False)
        return

    settings = get_server_settings(ctx.guild.id)
    bet_limits = settings.get("bet_limits", {})
    roulette_limit = bet_limits.get("roulette", {"min": 0, "max": "inf"})
    
    min_bet = roulette_limit.get("min", 0)
    max_bet = roulette_limit.get("max", "inf")

    if bet < min_bet:
        await ctx.reply(f"ルーレットの最低賭け金は **{money(min_bet)}** だよ。", mention_author=False)
        return

    if max_bet != "inf" and bet > max_bet:
        max_str = money(max_bet)
        await ctx.reply(f"ルーレットの最高賭け金は **{max_str}** までだよ。", mention_author=False)
        return

    current_score = get_score(ctx.author.id)
    if bet > current_score:
        await ctx.reply(f"残高が足りないよ！\n残高：**{money(current_score)}**", mention_author=False)
        return

    target_clean = target.strip().lower()
    valid_target = False
    if target_clean.isdigit() and 0 <= int(target_clean) <= 36:
        valid_target = True
    elif target_clean in ["red", "black", "赤", "黒", "odd", "even", "奇数", "偶数", "1 to 18", "19 to 36", "1 to 12", "13 to 24", "25 to 36"]:
        valid_target = True

    if not valid_target:
        await ctx.reply("賭ける対象が正しくないよ。（数字: 0-36, 色: red/black, 奇偶: odd/even など）", mention_author=False)
        return
    # 🎡 自分が賭けた位置にチップが置かれたボード画像を生成
    board_image_path = generate_roulette_table_image(target_clean)
    files = []
    if board_image_path and os.path.exists(board_image_path):
        files.append(discord.File(board_image_path, filename="roulette_confirm.png"))

    embed = discord.Embed(
        title="🎡 ルーレット ベット確認",
        description=(
            f"プレイヤー：{ctx.author.mention}\n"
            f"賭け金：**{money(bet)}**\n"
            f"賭け先：`{target}`\n\n"
            "内容とチップの位置を確認して下のボタンを押してね！"
        ),
        color=discord.Color.blurple()
    )
    
    if files:
        embed.set_image(url="attachment://roulette_confirm.png")

    view = RouletteConfirmView(ctx, bet, target_clean, target)
    msg = await ctx.reply(embed=embed, files=files if files else [], view=view, mention_author=False)
    view.message = msg



# ==================================================
# /userinfo DiscordユーザーIDから公開プロフィールを確認（Botオーナー専用）
# ==================================================

@bot.tree.command(
    name="userinfo",
    description="DiscordユーザーIDからユーザー情報を確認する（Botオーナー専用）",
)
@app_commands.describe(user_id="調べたいDiscordユーザーID（数字のみ）")
async def userinfo_command(interaction: discord.Interaction, user_id: str):
    if not await require_owner(interaction):
        return

    raw_id = str(user_id).strip()
    if not re.fullmatch(r"\d{17,20}", raw_id):
        await interaction.response.send_message(
            "有効なDiscordユーザーID（17〜20桁の数字）を入力してね。",
            ephemeral=True,
        )
        return

    await interaction.response.defer(ephemeral=True, thinking=True)
    try:
        user = await bot.fetch_user(int(raw_id))
    except discord.NotFound:
        await interaction.followup.send("そのIDのユーザーは見つからなかったよ。IDを確認してね。", ephemeral=True)
        return
    except discord.Forbidden:
        await interaction.followup.send("Discordからユーザー情報を取得する権限がありません。", ephemeral=True)
        return
    except discord.HTTPException:
        await interaction.followup.send("Discordへの問い合わせに失敗したよ。少し待ってから再試行してね。", ephemeral=True)
        return

    embed = discord.Embed(
        title="Discord ユーザー情報",
        color=discord.Color.blurple(),
        timestamp=user.created_at,
    )
    embed.add_field(name="ユーザー名", value=f"{user.name}", inline=True)
    embed.add_field(name="表示名", value=user.global_name or "未設定", inline=True)
    embed.add_field(name="ユーザーID", value=f"`{user.id}`", inline=False)
    embed.add_field(name="Botアカウント", value="はい" if user.bot else "いいえ", inline=True)
    embed.add_field(
        name="アカウント作成日時",
        value=discord.utils.format_dt(user.created_at, style="F"),
        inline=False,
    )

    shared_guilds = [
        guild.name for guild in bot.guilds
        if guild.get_member(user.id) is not None
    ]
    embed.add_field(
        name=f"Botとの共通サーバー（キャッシュ上 {len(shared_guilds)}件）",
        value="、".join(shared_guilds[:15]) if shared_guilds else "キャッシュ上では確認できません",
        inline=False,
    )
    if user.avatar:
        embed.set_thumbnail(url=user.display_avatar.url)

    await interaction.followup.send(embed=embed, ephemeral=True)


# ==================================================
# /servers Botの参加サーバー数（オーナー専用）
# ==================================================

@bot.tree.command(
    name="servers",
    description="Botが現在参加しているサーバー一覧を表示する",
)
async def servers_command(interaction: discord.Interaction):
    if not await require_owner(interaction):
        return

    # 先に応答を確保し、サーバー情報取得中のタイムアウトや二重応答を防ぐ
    if not interaction.response.is_done():
        await interaction.response.defer(ephemeral=True)

    guilds = sorted(bot.guilds, key=lambda guild: guild.name.casefold())
    embed = discord.Embed(
        title="🤖 Bot 参加サーバー一覧",
        description=f"現在 **{len(guilds):,} サーバー** に参加しています。",
        color=discord.Color.blurple(),
    )

    for index, guild in enumerate(guilds, start=1):
        owner_name = "取得できません"
        try:
            owner = guild.owner or await guild.fetch_member(guild.owner_id)
            owner_name = f"{owner}（ID: {guild.owner_id}）"
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            owner_name = f"ID: {guild.owner_id}"

        embed.add_field(
            name=f"{index}. {guild.name}",
            value=(
                f"**サーバーID:** `{guild.id}`\n"
                f"**メンバー数:** {guild.member_count if guild.member_count is not None else '不明'}\n"
                f"**オーナー:** {owner_name}"
            ),
            inline=False,
        )

    embed.set_footer(text="オーナー専用表示 • 実行時点の情報")
    await interaction.followup.send(embed=embed, ephemeral=True)


# ==================================================
# 所持金管理システム（必要に応じて既存のDBや別ファイルのものに変更してください）
# ==================================================
USER_SCORES = {}  # ユーザーID: 所持金 の辞書


def get_user_score(user_id: int) -> int:
  # 初期所持金は 1000 コインとする
  return USER_SCORES.get(user_id, 1000)


def update_user_score(user_id: int, amount: int):
  current = get_user_score(user_id)
  USER_SCORES[user_id] = current + amount


import asyncio
import os
import random
import discord
from discord.ext import commands

# ==================================================
# 共通の所持金管理（本来の残高と完全共有）
# ==================================================
# scores / get_score / set_score は上部の共通残高システムを使用する。
# ここでJSONを再読み込みすると、メモリ上の最新残高を古い内容で上書きする
# 原因になるため、再読み込みや関数の再定義はしない。

def update_user_score(user_id: int, amount: int):
  current = get_score(user_id)
  set_score(user_id, current + int(amount))


import asyncio
import os
import random
from discord import ui
import discord
from PIL import Image

# ==================================================
# ハイ＆ロー 設定
# ==================================================

HL_SUITS = ["spade", "club", "diamond", "heart"]
HL_RANKS = {
    1: "A",
    2: "2",
    3: "3",
    4: "4",
    5: "5",
    6: "6",
    7: "7",
    8: "8",
    9: "9",
    10: "10",
    11: "J",
    12: "Q",
    13: "K",
}


def hl_make_deck():
  deck = [
      {"suit": suit, "val": value} for suit in HL_SUITS for value in HL_RANKS
  ]
  deck.extend([
      {"suit": "joker", "val": "JOKER"},
      {"suit": "joker", "val": "JOKER"},
  ])
  random.shuffle(deck)
  return deck


def hl_card_label(card):
  if card["suit"] == "joker":
    return "🃏 JOKER"
  suit_symbols = {
      "spade": "♠",
      "club": "♣",
      "diamond": "♦",
      "heart": "♥",
  }
  return f"{suit_symbols[card['suit']]} {HL_RANKS[card['val']]}"


def hl_card_image_path(card):
  return get_card_image_path(card["suit"], card["val"])


def calculate_odds(deck: list, current_card: dict, high: bool) -> float:
  """残りデッキと現在のカードから、HIGH/LOWのオッズ（倍率）を確率に基づいて計算する"""
  if current_card["suit"] == "joker":
    return 2.0

  old_val = current_card["val"]
  total_remaining = len(deck)
  if total_remaining == 0:
    return 1.0

  count_target = 0
  for card in deck:
    if card["suit"] == "joker":
      continue
    if high and card["val"] > old_val:
      count_target += 1
    elif not high and card["val"] < old_val:
      count_target += 1

  if count_target == 0:
    return 0.0

  probability = count_target / total_remaining
  raw_odds = 1.0 / probability
  odds = round(raw_odds * 0.95, 2)

  return max(odds, 1.05)


class HighLowButton(ui.Button):

  def __init__(self, label, style, action_type, disabled=False):
    super().__init__(label=label, style=style, disabled=disabled)
    self.action_type = action_type

  async def callback(self, interaction: discord.Interaction):
    view: HighLowView = self.view
    if self.action_type == "high":
      await view.choose(interaction, True)
    elif self.action_type == "low":
      await view.choose(interaction, False)
    elif self.action_type == "same":
      await view.choose(interaction, None)
    elif self.action_type == "fin":
      await view.finish(
          interaction,
          f"ゲームを終了して精算したよ！連続正解：**{view.streak}回**",
          won=True,
      )


class HighLowView(discord.ui.LayoutView):

  def __init__(self, owner_id: int, deck: list, current: dict, bet: int, guild):
    super().__init__(timeout=180)
    self.owner_id = owner_id
    self.guild = guild
    game_settings = get_server_settings(guild.id if guild else None)
    self.card_mode = game_settings.get("hl_card_mode", "photo")
    self.deck = deck
    self.current = current
    self.last_comparison = None
    self.bet = bet
    self.current_prize = bet
    self.streak = 0
    self.finished = False
    self.end_status = None
    self.final_profit = 0
    self.image_path = f"cards/hl_{id(self)}.png"
    self.lock = asyncio.Lock()

    self.render_cards(show_back=True)
    self.rebuild_container()

  async def interaction_check(self, interaction: discord.Interaction) -> bool:
    if interaction.user.id != self.owner_id:
      await interaction.response.send_message(
          "このハイ＆ローを開始した人だけ操作できます。",
          ephemeral=True,
      )
      return False
    if self.finished:
      await interaction.response.send_message(
          "This game has ended.",
          ephemeral=True,
      )
      return False
    return True

  def card_emoji_text(self, show_back=True):
    # 負けた場合は、直前のカードと引いたカードを比較表示する。
    if self.finished and self.end_status == "Lose" and self.last_comparison:
      previous_card, revealed_card = self.last_comparison
      previous_emoji = get_card_emoji(previous_card["suit"], previous_card["val"]) or hl_card_label(previous_card)
      revealed_emoji = get_card_emoji(revealed_card["suit"], revealed_card["val"]) or hl_card_label(revealed_card)
      arrow_emoji = "<:emoji_6:1573327039774195863>"
      return f"{previous_emoji}　{arrow_emoji}　{revealed_emoji}"

    current_emoji = get_card_emoji(self.current["suit"], self.current["val"])
    if not current_emoji:
      current_emoji = hl_card_label(self.current)
    if show_back:
      back_emoji = get_card_emoji("back", 0) or "🂠"
      arrow_emoji = "<:emoji_6:1573327039774195863>"
      return f"{current_emoji}　{arrow_emoji}　{back_emoji}"
    return current_emoji

  def render_cards(self, show_back=True):
    if self.card_mode == "emoji":
      return True
    paths = [hl_card_image_path(self.current)]
    if show_back:
      paths.append(get_card_image_path("back", 0))
    image = merge_horizontal(paths)
    if image is None:
      return False

    # カードを従来表示の約1/3に縮小し、背景は完全な透明にする。
    display_size = (
        max(1, image.width // 3),
        max(1, image.height // 3),
    )
    image = image.resize(display_size, Image.Resampling.LANCZOS)
    image.save(self.image_path, format="PNG")
    return True

  def rebuild_container(self, show_back=True):
    self.clear_items()

    high_odds = calculate_odds(self.deck, self.current, True)
    low_odds = calculate_odds(self.deck, self.current, False)

    if self.finished:
      title_text = f"### {self.end_status}"
      won_value = f"+MTC {self.final_profit:,}" if self.final_profit > 0 else "0 MTC"
      desc_text = (
          f"**Bet** : **{self.bet:,} MTC**\n"
          f"**Won** : **{won_value}**"
      )
      if self.end_status != "Cash out":
        desc_text += (
            f"\n\n**Odds**\n"
            f"HIGH : **{high_odds}x**\n"
            f"LOW : **{low_odds}x**\n"
            f"SAME : **10x**"
        )
    else:
      title_text = "### HIGH&LOW"
      desc_text = (
          f"**Combo** : **{self.streak}**\n"
          f"**Bet** : **{self.bet:,} MTC**\n"
          f"**Won** : **{int(self.current_prize):,} MTC**\n\n"
          f"**Odds**\n"
          f"HIGH : **{high_odds}x**\n"
          f"LOW : **{low_odds}x**\n"
          f"SAME : **10x**"
      )

    accent_color = None
    if self.finished:
      if self.end_status == "Lose":
        accent_color = discord.Color.red()
      elif self.end_status == "Cash out":
        accent_color = discord.Color.green()

    card_component = (
        ui.MediaGallery(
            discord.MediaGalleryItem(
                media=f"attachment://{os.path.basename(self.image_path)}"
            )
        )
        if self.card_mode == "photo"
        else ui.TextDisplay(f"# {self.card_emoji_text(show_back=show_back)}")
    )

    container = ui.Container(
        ui.TextDisplay(title_text),
        card_component,
        ui.TextDisplay(desc_text),
        ui.TextDisplay(f"-# {len(self.deck)} cards"),
        ui.ActionRow(
            HighLowButton(
                "HIGH",
                discord.ButtonStyle.success,
                "high",
                disabled=self.finished,
            ),
            HighLowButton(
                "LOW", discord.ButtonStyle.danger, "low", disabled=self.finished
            ),
            HighLowButton(
                "SAME", discord.ButtonStyle.primary, "same", disabled=self.finished
            ),
            HighLowButton(
                "FIN",
                discord.ButtonStyle.secondary,
                "fin",
                disabled=self.finished,
            ),
        ),
        accent_color=accent_color,
    )

    self.add_item(container)

  async def update_message(
      self, interaction, description, show_back=True, disable=False
  ):
    self.rebuild_container(show_back=show_back)
    if self.card_mode == "photo":
      file = discord.File(
          self.image_path, filename=os.path.basename(self.image_path)
      )
      attachments = [file]
    else:
      attachments = []

    await interaction.response.edit_message(
        view=self,
        attachments=attachments,
    )

  async def finish(self, interaction, message, won=False):
    if self.finished:
      return
    self.finished = True

    final_payout = int(self.current_prize) if won else 0
    self.end_status = "Cash out" if won else "Lose"
    self.final_profit = final_payout - self.bet if won else 0
    if final_payout > 0:
      update_user_score(self.owner_id, final_payout)

    final_score = get_score(self.owner_id)
    if self.guild is not None:
      record_coin({
          "type": "highlow_settlement",
          "guild_id": self.guild.id,
          "user_id": str(self.owner_id),
          "balance": final_score,
      })
    profit = final_payout - self.bet
    if won:
      message += f"\n\n💰 **+{final_payout:,} コイン** を獲得しました！（所持金: {final_score:,} コイン）"
    else:
      message += f"\n\n💸 賭け金 **{self.bet:,} コイン** を失いました…（所持金: {final_score:,} コイン）"

    if profit > 0 and self.guild is not None:
      winner = bot.get_user(self.owner_id)
      if winner is None:
        try:
          winner = await bot.fetch_user(self.owner_id)
        except Exception:
          winner = None
      if winner is not None:
        await send_win_log(self.guild, winner, "HIGH&LOW", profit, final_payout, self.bet)
    if self.guild is not None:
      await send_coin_log(
          self.guild,
          discord.Embed(
              title="🃏 HIGH&LOW 精算ログ",
              description=(
                  f"ユーザー：<@{self.owner_id}> (`{self.owner_id}`)\n"
                  f"賭け金：**{money(self.bet)}**\n"
                  f"配当：**{money(final_payout)}**\n"
                  f"収支：**{money_change(profit)}**\n"
                  f"残高：**{money(final_score)}**\n"
                  f"Combo：**{self.streak}**"
              ),
              color=discord.Color.green() if won else discord.Color.red(),
          ),
      )

    await self.update_message(
        interaction, message, show_back=False, disable=True
    )

  async def choose(self, interaction, high=None):
    async with self.lock:
      if self.finished:
        await interaction.response.send_message(
            "This game has ended.",
            ephemeral=True,
        )
        return

      if not self.deck:
        await self.finish(
            interaction,
            f"山札がなくなったよ！連続正解：**{self.streak}回**",
            won=True,
        )
        return

      odds = None if high is None else calculate_odds(self.deck, self.current, high)
      if high is not None and odds <= 0.0:
        await interaction.response.send_message(
            "その選択肢に該当するカードが残っていません！別のほうを選んでね。",
            ephemeral=True,
        )
        return

      # Web OWO通常モードと同じく、3連勝ごとに0.25x（最大2.00x）を加算。
      combo_bonus = min(2.00, (self.streak // 3) * 0.25)
      effective_odds = round(odds + combo_bonus, 2) if high is not None else None

      next_card = self.deck.pop()
      self.last_comparison = (self.current.copy(), next_card.copy())
      old_rank = self.current["val"]
      next_rank = next_card["val"]

      if self.current["suit"] == "joker" or next_card["suit"] == "joker":
        self.current = next_card
        self.render_cards(show_back=True)
        await self.update_message(
            interaction,
            f"🃏 ジョーカー！引き分けだよ。連続正解数と賞金はそのまま。\\n次のカードは HIGH？ LOW？",
        )
        return

      if high is None:
        self.current = next_card
        self.render_cards(show_back=False)
        if old_rank == next_rank:
          self.current_prize = self.bet * 10
          await self.finish(
              interaction,
              f"🎯 SAME成功！同じ数字だよ！**10倍払い出し**！",
              won=True,
          )
        else:
          await self.finish(
              interaction,
              f"❌ SAME失敗！次のカードは **{hl_card_label(next_card)}** でした。",
              won=False,
          )
        return

      self.current = next_card
      self.render_cards(show_back=True)

      # OWO通常モードでは同じ数字は当たりではなく、HIGH/LOWの不正解。
      if old_rank == next_rank:
        await self.finish(
            interaction,
            f"❌ 同じ数字！HIGH / LOW は不正解だよ。次のカードは **{hl_card_label(next_card)}** でした。\\n連続正解：**{self.streak}回**",
            won=False,
        )
        return

      correct = (next_rank > old_rank) if high else (next_rank < old_rank)
      if correct:
        earned_bonus = max(1, int(self.bet * (effective_odds - 1.0)))
        self.streak += 1
        self.current_prize += earned_bonus
        await self.update_message(
            interaction,
            f"✅ 正解！(+{earned_bonus:,}コイン / オッズ{effective_odds}倍 / COMBO +{combo_bonus:.2f}x) 次のカードは **{hl_card_label(next_card)}**！\\n次のカードは HIGH？ LOW？",
        )
      else:
        await self.finish(
            interaction,
            f"❌ 不正解！次のカードは **{hl_card_label(next_card)}** でした。\\n連続正解：**{self.streak}回**",
            won=False,
        )

  async def on_timeout(self):
    if not self.finished:
      self.finished = True
      final_score = get_score(self.owner_id)
      if self.guild is not None:
        record_coin({
            "type": "highlow_timeout",
            "guild_id": self.guild.id,
            "user_id": str(self.owner_id),
            "balance": final_score,
        })
        await send_coin_log(
            self.guild,
            discord.Embed(
                title="🃏 HIGH&LOW タイムアウトログ",
                description=(
                    f"ユーザー：<@{self.owner_id}> (`{self.owner_id}`)\n"
                    f"賭け金：**{money(self.bet)}**\n"
                    f"配当：**{money(0)}**\n"
                    f"収支：**{money_change(-self.bet)}**\n"
                    f"残高：**{money(final_score)}**\n"
                    f"Combo：**{self.streak}**"
                ),
                color=discord.Color.red(),
            ),
        )
    try:
      if os.path.exists(self.image_path):
        os.remove(self.image_path)
    except OSError:
      pass


# ==================================================
# ==================================================
# TREASURE HUNT
# ==================================================

TH_LANES = 9
TH_GREEN_DEPTH = 3
TH_BROWN_DEPTH = 6
TH_LANE_LABELS = ["①", "②", "③", "④", "⑤", "⑥", "⑦", "⑧", "⑨"]
active_treasure_hunt_users = set()


class TreasureHuntView(discord.ui.View):
    def __init__(self, ctx, bet_amount, lane):
        super().__init__(timeout=600)
        self.ctx = ctx
        self.owner_id = ctx.author.id
        self.guild = ctx.guild
        self.bet = int(bet_amount)
        self.lock = asyncio.Lock()
        self.finished = False
        self.message = None
        self.selected_lane = int(lane) - 1
        self.total_digs = 0
        self.profit = 0
        self.found = []

        self.game_settings = get_server_settings(ctx.guild.id if ctx.guild else None)

        # 緑3段のどこか1マスに💰
        self.money_cell = (
            random.randrange(TH_LANES),
            random.randrange(TH_GREEN_DEPTH),
        )

        # 設定した確率で各レーンにダイヤを配置
        diamond_chance = self.game_settings.get("th_diamond_chance", 70)
        self.diamonds = {
            lane: (random.randrange(TH_BROWN_DEPTH) if random.random() * 100 < diamond_chance else None)
            for lane in range(TH_LANES)
        }

        # 設定した確率で宝箱を配置
        # 配置する場合、80%の確率でダイヤと同じレーンの「ダイヤより下」に置く
        self.chest = None
        if random.random() * 100 < self.game_settings.get("th_chest_chance", 25):
            below_diamond_positions = [
                (lane, depth)
                for lane in range(TH_LANES)
                for depth in range(TH_BROWN_DEPTH)
                if self.diamonds[lane] is not None
                and depth > self.diamonds[lane]
            ]

            all_possible_positions = [
                (lane, depth)
                for lane in range(TH_LANES)
                for depth in range(TH_BROWN_DEPTH)
                if self.diamonds[lane] != depth
            ]

            if below_diamond_positions and random.random() < 0.80:
                self.chest = random.choice(below_diamond_positions)
            else:
                self.chest = random.choice(all_possible_positions)

        # 各レーンは設定した確率で、茶色6段のどこかに岩を1個配置
        self.rocks = set()
        rock_chance = self.game_settings.get("th_rock_chance", 50)
        for lane in range(TH_LANES):
            if random.random() * 100 < rock_chance:
                possible = [
                    depth for depth in range(TH_BROWN_DEPTH)
                    if self.diamonds[lane] != depth
                    and self.chest != (lane, depth)
                ]
                if possible:
                    self.rocks.add((lane, random.choice(possible)))

        # 選んだレーンの掘削位置。0〜2=緑、3〜8=茶色
        self.depths = [0] * TH_LANES
        self.revealed = [
            [None for _ in range(TH_GREEN_DEPTH + TH_BROWN_DEPTH)]
            for _ in range(TH_LANES)
        ]

        self.add_item(TreasureHuntDigButton())
        self.add_item(TreasureHuntAllDigButton())
        self.add_item(TreasureHuntFinButton())

    def render_map(self, reveal_all=False):
        # Discord上で数字と9列をそろえるため、等幅コードブロックで表示
        lines = [" ".join(TH_LANE_LABELS)]
        for depth in range(TH_GREEN_DEPTH + TH_BROWN_DEPTH):
            row = []
            for lane in range(TH_LANES):
                cell = self.revealed[lane][depth]
                if reveal_all and depth < TH_GREEN_DEPTH:
                    if self.money_cell == (lane, depth):
                        cell = "💰"
                    elif cell is None:
                        cell = "🟩"
                elif reveal_all and depth >= TH_GREEN_DEPTH:
                    brown_depth = depth - TH_GREEN_DEPTH
                    if self.diamonds[lane] == brown_depth:
                        cell = "💎"
                    elif self.chest == (lane, brown_depth):
                        cell = "🪎"
                    elif (lane, brown_depth) in self.rocks:
                        cell = "🪨"
                    elif cell is None:
                        cell = "🟫"
                elif cell is None:
                    cell = "🟩" if depth < TH_GREEN_DEPTH else "🟫"
                row.append(cell)
            lines.append("".join(row))
        return chr(96) * 3 + "\n" + "\n".join(lines) + "\n" + chr(96) * 3

    def make_embed(self, status=None, reveal_all=False):
        embed = discord.Embed(
            title="⛏️ TREASURE HUNT",
            description=self.render_map(reveal_all=reveal_all),
            color=discord.Color.gold() if self.finished else discord.Color.green(),
        )
        lane_text = TH_LANE_LABELS[self.selected_lane] if self.selected_lane is not None else "-"
        result_text = status or ("\n".join(self.found[-3:]) if self.found else "-")
        embed.add_field(
            name="STATUS",
            value=(
                f"Bet : {money(self.bet)}\n"
                f"Digs : {self.total_digs}\n"
                f"Won : {money_change(self.profit)}\n"
                f"Balance : {money(get_score(self.owner_id))}\n"
                f"LANE : {lane_text}\n"
                f"Result : {result_text}"
            ),
            inline=False,
        )
        return embed

    async def select_lane(self, interaction, lane):
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("This game has ended.", ephemeral=True)
                return
            if self.selected_lane is not None and self.selected_lane != lane:
                await interaction.response.send_message(
                    f"レーン{TH_LANE_LABELS[self.selected_lane]}を選択済みだよ。他のレーンには変更できないよ。",
                    ephemeral=True,
                )
                return
            self.selected_lane = lane
            # レーン選択後は①〜⑨の選択ボタンを表示から取り除く
            for item in list(self.children):
                if isinstance(item, TreasureHuntLaneButton):
                    self.remove_item(item)
            await interaction.response.edit_message(
                embed=self.make_embed(f"レーン {TH_LANE_LABELS[lane]} を選択したよ。DIGで掘ってね。"),
                view=self,
            )

    async def dig_selected(self, interaction):
        await self.dig_lane(interaction, max_cells=1)

    async def dig_all_selected(self, interaction):
        await self.dig_lane(interaction, max_cells=None)

    async def dig_lane(self, interaction, max_cells=1):
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("This game has ended.", ephemeral=True)
                return

            lane = self.selected_lane
            total_depth = TH_GREEN_DEPTH + TH_BROWN_DEPTH
            start_depth = self.depths[lane]
            if start_depth >= total_depth:
                await interaction.response.send_message("このレーンは一番下まで掘り終わっているよ。", ephemeral=True)
                return

            end_depth = total_depth if max_cells is None else min(total_depth, start_depth + max_cells)
            # ALL DIGは残りマスをまとめて掘る。必要額を先に確認し、不足時は何も掘らない。
            total_cost = 0
            for depth in range(start_depth, end_depth):
                brown_depth = depth - TH_GREEN_DEPTH
                is_rock = depth >= TH_GREEN_DEPTH and (lane, brown_depth) in self.rocks
                total_cost += self.bet * (2 if is_rock else 1)

            score = get_score(self.owner_id)
            if score < total_cost:
                await interaction.response.send_message(
                    f"残高が足りないよ。必要額：**{money(total_cost)}** / 残高：**{money(score)}**",
                    ephemeral=True,
                )
                return

            # ALL DIGは処理に時間がかかるため、先に応答を確定してUnknown interactionを防ぐ
            await interaction.response.defer()

            results = []
            for depth in range(start_depth, end_depth):
                brown_depth = depth - TH_GREEN_DEPTH
                is_rock = depth >= TH_GREEN_DEPTH and (lane, brown_depth) in self.rocks
                dig_cost = self.bet * 2 if is_rock else self.bet

                set_score(self.owner_id, get_score(self.owner_id) - dig_cost)
                self.profit -= dig_cost
                self.total_digs += 1

                result = None
                if depth < TH_GREEN_DEPTH:
                    if self.money_cell == (lane, depth):
                        multiplier = random.randint(self.game_settings.get("th_green_min_multiplier", 9), self.game_settings.get("th_green_max_multiplier", 15))
                        payout = self.bet * multiplier
                        set_score(self.owner_id, get_score(self.owner_id) + payout)
                        self.profit += payout
                        result = f"💰 Green Money **{multiplier}x** / **+{money(payout)}**"
                        self.found.append(result)
                        self.revealed[lane][depth] = "💰"
                    else:
                        self.revealed[lane][depth] = "⬛"
                else:
                    if is_rock:
                        self.revealed[lane][depth] = "🪨"
                        result = f"🪨 ROCK / Dig cost **{money(dig_cost)} (2x)**"
                    elif self.diamonds[lane] == brown_depth:
                        diamond_type = random.choices(
                            ["Small Dia", "Medium Dia", "BIG Dia"],
                            weights=[75, 24, 1],
                            k=1,
                        )[0]
                        multiplier = self.game_settings.get("th_diamond_payouts", {"small": 5, "medium": 15, "big": 75}).get(
                            {"Small Dia": "small", "Medium Dia": "medium", "BIG Dia": "big"}[diamond_type], 5
                        )
                        payout = self.bet * multiplier
                        set_score(self.owner_id, get_score(self.owner_id) + payout)
                        self.profit += payout
                        result = f"💎 **{diamond_type}** / **{multiplier}x** / **+{money(payout)}**"
                        self.found.append(result)
                        self.revealed[lane][depth] = "💎"
                    elif self.chest == (lane, brown_depth):
                        chest_multiplier = self.game_settings.get("th_chest_payout", 150)
                        payout = self.bet * chest_multiplier
                        set_score(self.owner_id, get_score(self.owner_id) + payout)
                        self.profit += payout
                        result = f"🪎 **TREASURE CHEST** / **{chest_multiplier}x** / **+{money(payout)}**"
                        self.found.append(result)
                        self.revealed[lane][depth] = "🪎"
                    else:
                        self.revealed[lane][depth] = "⬛"

                self.depths[lane] = depth + 1
                if result:
                    results.append(result)

                current_score = get_score(self.owner_id)
                record_coin({
                    "type": "treasure_hunt_dig",
                    "timestamp": datetime.now(timezone.utc).timestamp(),
                    "guild_id": self.guild.id if self.guild else None,
                    "user_id": str(self.owner_id),
                    "username": str(self.ctx.author),
                    "bet": self.bet,
                    "dig_cost": dig_cost,
                    "lane": lane + 1,
                    "depth": depth + 1,
                    "balance": current_score,
                    "profit": self.profit,
                })

            if self.depths[lane] >= total_depth:
                self.finished = True
                active_treasure_hunt_users.discard(self.owner_id)
                for item in self.children:
                    item.disabled = True
                results.append("このレーンを最後まで掘ったよ。")
                await interaction.edit_original_response(
                    embed=self.make_embed("\n".join(results) or "ALL DIG 完了。", reveal_all=True),
                    view=self,
                )
                await self.send_final_log("レーン完掘")
                return

            if max_cells is None:
                status = f"ALL DIG — {end_depth - start_depth}マス掘ったよ。"
            else:
                status = f"レーン {TH_LANE_LABELS[lane]} を1マス掘ったよ。"
            if results:
                status += "\n" + "\n".join(results)
            await interaction.edit_original_response(embed=self.make_embed(status), view=self)

    async def finish_game(self, interaction):
        async with self.lock:
            if self.finished:
                await interaction.response.send_message("This game has ended.", ephemeral=True)
                return
            self.finished = True
            active_treasure_hunt_users.discard(self.owner_id)
            for item in self.children:
                item.disabled = True
            await interaction.response.edit_message(
                embed=self.make_embed("FIN — ゲーム終了。本来の宝の位置を公開したよ。", reveal_all=True),
                view=self,
            )
            await self.send_final_log("FIN")

    async def send_final_log(self, reason):
        if self.guild is None:
            return
        try:
            await send_coin_log(
                self.guild,
                discord.Embed(
                    title="⛏️ TREASURE HUNT LOG",
                    description=(
                        f"ユーザー：{self.ctx.author.mention} (`{self.owner_id}`)\n"
                        f"BET / DIG：**{money(self.bet)}**\n"
                        f"Digs：**{self.total_digs}**\n"
                        f"Won：**{money_change(self.profit)}**\n"
                        f"残高：**{money(get_score(self.owner_id))}**\n"
                        f"終了理由：{reason}"
                    ),
                    color=discord.Color.green() if self.profit >= 0 else discord.Color.red(),
                ),
            )
            if self.profit > 0:
                await send_win_log(
                    self.guild,
                    self.ctx.author,
                    "TREASURE HUNT",
                    self.profit,
                    self.profit + self.bet,
                    self.bet,
                    f"Digs: {self.total_digs} / {reason}",
                )
        except Exception:
            print("[TREASURE HUNT LOG ERROR]")
            traceback.print_exc()

    async def on_timeout(self):
        if self.finished:
            return
        self.finished = True
        active_treasure_hunt_users.discard(self.owner_id)
        for item in self.children:
            item.disabled = True
        if self.message:
            try:
                await self.message.edit(
                    embed=self.make_embed("TIMEOUT — ゲーム終了。宝の位置を公開したよ。", reveal_all=True),
                    view=self,
                )
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        await self.send_final_log("タイムアウト")


class TreasureHuntLaneButton(discord.ui.Button):
    def __init__(self, lane):
        super().__init__(
            label=TH_LANE_LABELS[lane],
            style=discord.ButtonStyle.success,
            row=lane // 5,
        )
        self.lane = lane

    async def callback(self, interaction: discord.Interaction):
        view = self.view
        if interaction.user.id != view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await view.select_lane(interaction, self.lane)


class TreasureHuntDigButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="DIG", style=discord.ButtonStyle.primary, row=2)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await self.view.dig_selected(interaction)


class TreasureHuntAllDigButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="ALL DIG", style=discord.ButtonStyle.success, row=2)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await self.view.dig_all_selected(interaction)


class TreasureHuntFinButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="FIN", style=discord.ButtonStyle.danger, row=2)

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.view.owner_id:
            await interaction.response.send_message("このゲームを開始した人だけ操作できるよ。", ephemeral=True)
            return
        await self.view.finish_game(interaction)


@bot.command(name="th")
async def treasure_hunt_command(ctx: commands.Context, bet: str, lane: str):
    """宝探しゲームを開始（例：.th 100 1）"""
    if ctx.guild is None:
        await ctx.send("サーバー内で使ってね。")
        return
    try:
        bet_amount = int(str(bet).replace(",", "").strip())
        lane_number = int(str(lane).strip())
    except (TypeError, ValueError):
        await ctx.send("使い方：`.th 賭け金 1〜9`（例：`.th 100 3`）")
        return
    if bet_amount <= 0:
        await ctx.send("賭け金は1以上を指定してください。")
        return
    if lane_number < 1 or lane_number > TH_LANES:
        await ctx.send("レーンは1〜9から選んでね。")
        return
    if ctx.author.id in active_treasure_hunt_users:
        await ctx.send("すでにTREASURE HUNTをプレイ中だよ。")
        return

    # レーンはコマンドで指定。開始時には残高を引かず、DIG時に徴収する。
    view = TreasureHuntView(ctx, bet_amount, lane_number)
    active_treasure_hunt_users.add(ctx.author.id)
    try:
        view.message = await ctx.send(
            embed=view.make_embed(f"レーン {TH_LANE_LABELS[lane_number - 1]} を選択。DIGで掘ってね。"),
            view=view,
        )
    except Exception:
        active_treasure_hunt_users.discard(ctx.author.id)
        raise


@bot.group(name="o", invoke_without_command=True)
async def owo_helper(ctx: commands.Context):
    await ctx.send("使い方: o hl — OwOの進行中HighLowを分析するよ。")


@owo_helper.command(name="hl")
async def owo_highlow_advice(ctx: commands.Context):
    """同じチャンネルの最新OwO HighLowカードを確率分析する。"""
    state = latest_owo_hl_cards.get(ctx.channel.id)
    if not state:
        await ctx.send("OwOのHighLowカードをまだ検出できていないよ。ゲーム画面を表示してから o hl を実行してね。")
        return
    rank = state["rank"]
    higher = (14 - rank) * 4
    lower = (rank - 2) * 4
    same = 3
    probabilities = {"HIGHER": higher / 51, "LOWER": lower / 51, "SAME": same / 51}
    best = max(probabilities, key=probabilities.get)
    lines = [f"{name}: {prob * 100:.1f}%" for name, prob in probabilities.items()]
    await ctx.send(
        f"OwO HighLow 分析\n現在のカード: {state['text']} ({rank})\n"
        f"推定で最も出やすい選択: {best}\n" + "\n".join(lines) +
        "\n※標準52枚デッキを仮定した概算。OwO側の仕様や既出カードは未反映。"
    )


@bot.command(name="hl", aliases=["highlow"])
async def highlow_command(ctx: commands.Context, bet: str = "100"):
    """ハイ＆ローを開始（例: .hl 500, .hl all）"""
    score = get_score(ctx.author.id)

    # 「all」が指定された場合の判定
    if bet.lower() == "all":
        if score <= 250000:
            bet_amount = score
        else:
            bet_amount = 250000
    else:
        try:
            bet_amount = int(bet)
        except ValueError:
            await ctx.send(
                "賭け金には数値を指定するか、`all` を指定してください。",
                ephemeral=True,
            )
            return

    settings = get_server_settings(ctx.guild.id if ctx.guild else None)
    hl_limit = settings.get("bet_limits", {}).get("hl", {"min": 0, "max": "inf"})
    min_bet = int(hl_limit.get("min", 0))
    max_bet = hl_limit.get("max", "inf")

    if bet_amount <= 0:
        await ctx.send("賭け金は1以上の数値を指定してください。", ephemeral=True)
        return
    if bet_amount < min_bet:
        await ctx.send(f"ハイ＆ローの最低賭け金は **{money(min_bet)}** だよ。")
        return
    if max_bet != "inf" and bet_amount > int(max_bet):
        await ctx.send(f"ハイ＆ローの最高賭け金は **{money(max_bet)}** までだよ。")
        return

    if score < bet_amount:
        await ctx.send(
            f"所持金が足りません！ 現在の所持金: **{score:,} コイン**",
            ephemeral=True,
        )
        return

    # 本来の残高から賭け金を差し引く
    update_user_score(ctx.author.id, -bet_amount)
    score_after_bet = get_score(ctx.author.id)

    if ctx.guild is not None:
        record_coin({
            "type": "highlow_bet",
            "guild_id": ctx.guild.id,
            "user_id": str(ctx.author.id),
            "balance": score_after_bet,
        })
        await send_coin_log(
            ctx.guild,
            discord.Embed(
                title="🃏 HIGH&LOW ベットログ",
                description=(
                    f"ユーザー：{ctx.author.mention} (`{ctx.author.id}`)\n"
                    f"賭け金：**{money(bet_amount)}**\n"
                    f"ベット後残高：**{money(score_after_bet)}**"
                ),
                color=discord.Color.orange(),
            ),
        )

    deck = hl_make_deck()
    current = deck.pop()
    view = HighLowView(ctx.author.id, deck, current, bet_amount, ctx.guild)

    # HighLowView は LayoutView（Components V2）なので、通常の Embed は渡さず
    # View 内の Container とカード画像ファイルをそのまま送信する。
    try:
        if view.card_mode == "photo":
            if not os.path.exists(view.image_path):
                raise FileNotFoundError(f"HIGH&LOW card image not found: {view.image_path}")
            await ctx.send(
                file=discord.File(view.image_path, filename=os.path.basename(view.image_path)),
                view=view,
            )
        else:
            await ctx.send(view=view)
    except Exception:
        # 開始画面の送信に失敗した場合は、先に徴収したベットを返金する。
        update_user_score(ctx.author.id, bet_amount)
        raise

# ==================================================
# 景品配布機能
# ==================================================
from giveaway_feature import setup_giveaway
from race_feature import setup_race

setup_giveaway(bot, get_score, set_score, send_coin_log, OWNER_USER_ID)
setup_race(bot, get_score, set_score, money)


# ==================================================
# 大量メンション対策設定コマンド
# ==================================================

# スラッシュコマンド共通制限
# ==================================================

async def server_owner_slash_check(interaction: discord.Interaction):
    # MINATANNから移行した便利機能は、サーバーオーナーまたは管理者が利用可能
    command = interaction.command
    if command is not None:
        callback_module = getattr(command.callback, "__module__", "")
        if callback_module in {"minatann_features", "video_feature"}:
            return (
                interaction.guild is not None
                and (
                    interaction.user.id == interaction.guild.owner_id
                    or interaction.user.guild_permissions.administrator
                )
            )

        # 既存のBot所有者専用コマンドは、従来の require_owner 判定に任せる
        try:
            callback_source = inspect.getsource(command.callback)
        except (OSError, TypeError):
            callback_source = ""

        if "require_owner(" in callback_source:
            return True

    # サーバー内の通常スラッシュコマンドは、そのサーバーのオーナーのみ
    if interaction.guild is None:
        await interaction.response.send_message(
            "このコマンドはサーバー内のオーナーだけが使えます。",
            ephemeral=True,
        )
        return False

    if interaction.user.id != interaction.guild.owner_id:
        message = "❌ このスラッシュコマンドを使えるのは、このサーバーのオーナーだけです。"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
        return False

    return True


# CommandTreeの共通チェックとして登録
bot.tree.interaction_check = server_owner_slash_check

# MINATANNの便利機能をMbotへ統合（元のMINATANNリポジトリは変更しない）
from minatann_features import register_minatann_features
register_minatann_features(bot)



# ==================================================
# 起動
# ==================================================

if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("環境変数 DISCORD_TOKEN が設定されていません。")

    Thread(target=run_web, daemon=True).start()
    bot.run(TOKEN)