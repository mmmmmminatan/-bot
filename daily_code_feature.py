"""Daily Mbet reward-code automation controlled from Discord."""
import asyncio
import json
import secrets
import string
import traceback
from datetime import datetime, timedelta, timezone

import discord
from discord import app_commands

GUILD_ID = 1587937255257800836
CHANNEL_ID = 1588110256729231501
JST = timezone(timedelta(hours=9))
DEFAULTS = {
    "enabled": True,
    "reward": 2_000_000,
    "max_uses": 5,
    "hour": 9,
    "minute": 0,
    "message": "🎁 **NEW DAILY CASINO CODE!!**",
    "last_sent_date": None,
    "required_primary_guild_id": str(GUILD_ID),
}

def _ensure(connection):
    with connection.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS web_reward_codes (
                code TEXT PRIMARY KEY, currency TEXT NOT NULL CHECK (currency IN ('OWO','MTC')),
                reward BIGINT NOT NULL CHECK (reward > 0), conditions JSONB NOT NULL DEFAULT '{}'::jsonb,
                max_uses BIGINT, used_count BIGINT NOT NULL DEFAULT 0, active BOOLEAN NOT NULL DEFAULT TRUE,
                created_by TEXT NOT NULL, created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mbet_daily_code_settings (
                id INTEGER PRIMARY KEY,
                payload JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
        """)
        cur.execute("SELECT payload FROM mbet_daily_code_settings WHERE id=1")
        row = cur.fetchone()
        if not row:
            cur.execute(
                "INSERT INTO mbet_daily_code_settings(id,payload) VALUES (1,%s::jsonb)",
                (json.dumps(DEFAULTS),),
            )
            return dict(DEFAULTS)
        payload = row[0] if isinstance(row[0], dict) else json.loads(row[0])
        return {**DEFAULTS, **payload}

def _load(connect, db_url):
    with connect(db_url, connect_timeout=8) as conn:
        return _ensure(conn)

def _save(connect, db_url, data):
    with connect(db_url, connect_timeout=8) as conn:
        _ensure(conn)
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE mbet_daily_code_settings SET payload=%s::jsonb, updated_at=NOW() WHERE id=1",
                (json.dumps(data, ensure_ascii=False),),
            )

def _issue(connect, db_url, data, owner_id):
    alphabet = string.ascii_uppercase + string.digits
    with connect(db_url, connect_timeout=8) as conn:
        _ensure(conn)
        with conn.cursor() as cur:
            for _ in range(12):
                code = "MBET-" + "".join(secrets.choice(alphabet) for _ in range(6))
                cur.execute("""
                    INSERT INTO web_reward_codes
                    (code,currency,reward,conditions,max_uses,created_by)
                    VALUES (%s,'OWO',%s,%s::jsonb,%s,%s)
                    ON CONFLICT (code) DO NOTHING
                    RETURNING code
                """, (code, int(data["reward"]), json.dumps({"required_bet_multiplier": 0, "min_owo_deposit": None, "required_primary_guild_id": str(data.get("required_primary_guild_id") or GUILD_ID)}), int(data["max_uses"]), str(owner_id)))
                row = cur.fetchone()
                if row:
                    return row[0]
        raise RuntimeError("コードを一意に生成できませんでした")

REDEEM_URL = "https://mbet.up.railway.app"

def _server_money_face(bot):
    """Return the server's custom money_face emoji, with a safe fallback."""
    for guild in bot.guilds:
        for emoji in guild.emojis:
            if emoji.name.lower().replace(" ", "_") in {"money_face", "moneyface"}:
                return str(emoji)
    return "🤑"


def _daily_code_embed(bot, code, data):
    """Build a readable embed; keep each item on its own line."""
    money_face = _server_money_face(bot)
    embed = discord.Embed(
        title=f"{money_face} NEW DAILY CASINO CODE!!",
        description=(
            "🎁 **新しいデイリーカジノコード！**\n\n"
            f"🎟️ **CODE**\n`{code}`\n\n"
            f"💎 **REWARD**\n**{int(data['reward']):,} OwO**\n\n"
            f"👥 **先着 {int(data['max_uses'])} 人限定！**\n"
            "👇 **下のボタンからすぐに引き換え！**"
        ),
        color=discord.Color.gold(),
        url=REDEEM_URL,
    )
    embed.set_footer(text="MBET DAILY REWARD")
    return embed

class DailyCodeRedeemView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)
        self.add_item(discord.ui.Button(
            label="今すぐ引き換える",
            style=discord.ButtonStyle.link,
            url=REDEEM_URL,
            emoji="🎁",
        ))

async def _publish(bot, connect, db_url, owner_id, force=False):
    data = await asyncio.to_thread(_load, connect, db_url)
    today = datetime.now(JST).date().isoformat()
    if not force and (not data.get("enabled") or data.get("last_sent_date") == today):
        return False, "本日の投稿は完了済み、または自動配布がOFFです。"
    code = await asyncio.to_thread(_issue, connect, db_url, data, owner_id)
    channel = bot.get_channel(CHANNEL_ID)
    if channel is None:
        channel = await bot.fetch_channel(CHANNEL_ID)
    await channel.send(embed=_daily_code_embed(bot, code, data), view=DailyCodeRedeemView(), allowed_mentions=discord.AllowedMentions.none())
    data["last_sent_date"] = today
    await asyncio.to_thread(_save, connect, db_url, data)
    return True, code

async def _scheduler(bot, connect, db_url, owner_id):
    await bot.wait_until_ready()
    while not bot.is_closed():
        try:
            data = await asyncio.to_thread(_load, connect, db_url)
            now = datetime.now(JST)
            target = now.replace(hour=int(data["hour"]), minute=int(data["minute"]), second=0, microsecond=0)
            if now >= target and data.get("enabled") and data.get("last_sent_date") != now.date().isoformat():
                await _publish(bot, connect, db_url, owner_id)
            now = datetime.now(JST)
            target = now.replace(hour=int(data["hour"]), minute=int(data["minute"]), second=0, microsecond=0)
            if target <= now:
                target += timedelta(days=1)
            await asyncio.sleep(max(5, min((target-now).total_seconds(), 60)))
        except asyncio.CancelledError:
            raise
        except Exception:
            print("[DAILY CODE] scheduler error")
            traceback.print_exc()
            await asyncio.sleep(30)

class DailyCodeSettingsModal(discord.ui.Modal, title="Daily Code 設定"):
    reward = discord.ui.TextInput(label="1人あたりの付与OwO", default="2000000", max_length=12)
    max_uses = discord.ui.TextInput(label="使用可能人数", default="5", max_length=6)
    hour = discord.ui.TextInput(label="投稿時刻（時・0〜23）", default="9", max_length=2)
    minute = discord.ui.TextInput(label="投稿時刻（分・0〜59）", default="0", max_length=2)
    message = discord.ui.TextInput(label="告知メッセージ", default="🎁 NEW DAILY CASINO CODE!!", max_length=180)

    def __init__(self, connect, db_url, author_id):
        super().__init__()
        self.connect, self.db_url, self.author_id = connect, db_url, author_id

    async def on_submit(self, interaction):
        try:
            reward, count = int(self.reward.value), int(self.max_uses.value)
            hour, minute = int(self.hour.value), int(self.minute.value)
            if not (1 <= reward <= 2_000_000_000 and 1 <= count <= 10000 and 0 <= hour <= 23 and 0 <= minute <= 59):
                raise ValueError
            data = await asyncio.to_thread(_load, self.connect, self.db_url)
            data.update(reward=reward, max_uses=count, hour=hour, minute=minute, message=self.message.value.strip() or DEFAULTS["message"])
            await asyncio.to_thread(_save, self.connect, self.db_url, data)
            await interaction.response.send_message(
                f"✅ 保存したよ！\n付与：{reward:,} OwO × {count}人\n投稿時刻：毎日 {hour:02d}:{minute:02d}（日本時間）",
                ephemeral=True,
            )
        except Exception:
            await interaction.response.send_message("設定を保存できなかったよ。入力値とDB接続を確認してね。", ephemeral=True)

class DailyCodePanel(discord.ui.View):
    def __init__(self, connect, db_url, owner_id):
        super().__init__(timeout=300)
        self.connect, self.db_url, self.owner_id = connect, db_url, owner_id

    async def interaction_check(self, interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Botオーナー専用だよ。", ephemeral=True)
            return False
        return True

    @discord.ui.button(label="設定変更", emoji="⚙️", style=discord.ButtonStyle.primary)
    async def settings(self, interaction, button):
        data = await asyncio.to_thread(_load, self.connect, self.db_url)
        modal = DailyCodeSettingsModal(self.connect, self.db_url, self.owner_id)
        modal.reward.default = str(data["reward"])
        modal.max_uses.default = str(data["max_uses"])
        modal.hour.default = str(data["hour"])
        modal.minute.default = str(data["minute"])
        modal.message.default = str(data["message"])
        await interaction.response.send_modal(modal)

    @discord.ui.button(label="今すぐ発行", emoji="🎁", style=discord.ButtonStyle.success)
    async def publish_now(self, interaction, button):
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            ok, result = await _publish(interaction.client, self.connect, self.db_url, self.owner_id, force=True)
            await interaction.followup.send(f"✅ 投稿したよ。コード：`{result}`", ephemeral=True)
        except Exception:
            traceback.print_exc()
            await interaction.followup.send("❌ 発行・投稿に失敗したよ。DBとチャンネル権限を確認してね。", ephemeral=True)

    @discord.ui.button(label="自動配布 ON/OFF", emoji="🔄", style=discord.ButtonStyle.secondary)
    async def toggle(self, interaction, button):
        data = await asyncio.to_thread(_load, self.connect, self.db_url)
        data["enabled"] = not bool(data.get("enabled"))
        await asyncio.to_thread(_save, self.connect, self.db_url, data)
        await interaction.response.send_message("自動配布：" + ("ON" if data["enabled"] else "OFF"), ephemeral=True)

def setup_daily_code(bot, connect, db_url, owner_id):
    group = app_commands.Group(name="dailycode", description="毎日配布コードの管理")
    @group.command(name="panel", description="Daily Codeの設定パネルを開く")
    async def panel(interaction: discord.Interaction):
        if interaction.user.id != owner_id:
            await interaction.response.send_message("Botオーナー専用だよ。", ephemeral=True)
            return
        data = await asyncio.to_thread(_load, connect, db_url)
        embed = discord.Embed(title="🎁 Daily Code 管理", color=discord.Color.gold())
        embed.description = (
            f"状態：**{'ON' if data['enabled'] else 'OFF'}**\n"
            f"付与：**{int(data['reward']):,} OwO**\n"
            f"人数：**{int(data['max_uses'])}人**\n"
            f"投稿時刻：**毎日 {int(data['hour']):02d}:{int(data['minute']):02d} JST**\n"
            f"送信先：**#{CHANNEL_ID}**"
        )
        await interaction.response.send_message(embed=embed, view=DailyCodePanel(connect, db_url, owner_id), ephemeral=True)

    bot.tree.add_command(group)
    async def start_scheduler():
        if not getattr(bot, "_daily_code_scheduler_started", False):
            bot._daily_code_scheduler_started = True
            asyncio.create_task(_scheduler(bot, connect, db_url, owner_id))

    bot.add_listener(start_scheduler, "on_ready")
