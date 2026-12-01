import asyncio
import json
import os
import re
import secrets
import traceback
from datetime import datetime, timezone
from pathlib import Path

import discord
from discord import app_commands

DATA_DIR = Path(os.getenv("DATA_DIR", "."))
VOTE_FILE = DATA_DIR / "votes.json"
DATABASE_URL = os.getenv("DATABASE_URL")
votes = {}
locks = {}
tasks = {}
restored = False


def load_data():
    global votes
    value = {}
    try:
        if VOTE_FILE.exists():
            with VOTE_FILE.open("r", encoding="utf-8") as f:
                loaded = json.load(f)
            value = loaded if isinstance(loaded, dict) else {}
    except Exception:
        traceback.print_exc()
    if DATABASE_URL:
        try:
            import psycopg2
            with psycopg2.connect(DATABASE_URL, connect_timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute("""CREATE TABLE IF NOT EXISTS bot_json_data (
                        data_key TEXT PRIMARY KEY, payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
                    cur.execute("SELECT payload FROM bot_json_data WHERE data_key=%s", (str(VOTE_FILE),))
                    row = cur.fetchone()
                    if row:
                        votes = row[0] if isinstance(row[0], dict) else {}
                        return
                    cur.execute("INSERT INTO bot_json_data (data_key,payload) VALUES (%s,%s::jsonb) ON CONFLICT DO NOTHING",
                                (str(VOTE_FILE), json.dumps(value, ensure_ascii=False)))
        except Exception:
            traceback.print_exc()
    votes = value


def save_data():
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = VOTE_FILE.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(votes, f, ensure_ascii=False, indent=2)
        tmp.replace(VOTE_FILE)
    except Exception:
        traceback.print_exc()
    if DATABASE_URL:
        try:
            import psycopg2
            with psycopg2.connect(DATABASE_URL, connect_timeout=10) as conn:
                with conn.cursor() as cur:
                    cur.execute("""CREATE TABLE IF NOT EXISTS bot_json_data (
                        data_key TEXT PRIMARY KEY, payload JSONB NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())""")
                    cur.execute("""INSERT INTO bot_json_data(data_key,payload,updated_at)
                        VALUES (%s,%s::jsonb,NOW()) ON CONFLICT(data_key)
                        DO UPDATE SET payload=EXCLUDED.payload,updated_at=NOW()""",
                        (str(VOTE_FILE), json.dumps(votes, ensure_ascii=False)))
        except Exception:
            traceback.print_exc()


load_data()


def parse_duration(value):
    m = re.fullmatch(r"\s*(\d+)\s*([mhd])\s*", str(value).lower())
    if not m:
        return None
    seconds = int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]
    return seconds if 60 <= seconds <= 604800 else None


def lock_for(vid):
    return locks.setdefault(vid, asyncio.Lock())


def counts(data):
    result = [0] * len(data["options"])
    for selected in data.get("ballots", {}).values():
        for index in selected:
            if 0 <= int(index) < len(result):
                result[int(index)] += 1
    return result


def make_embed(data):
    active = data["status"] == "active"
    total = len(data.get("ballots", {}))
    values = counts(data)
    lines = []
    for i, option in enumerate(data["options"]):
        pct = (values[i] / total * 100) if total else 0
        bars = "🟦" * round(pct / 10) + "▫️" * (10 - round(pct / 10))
        lines.append(f"**{i + 1}. {discord.utils.escape_markdown(option)}**\n{bars} {values[i]}票（{pct:.1f}%）")
    embed = discord.Embed(
        title=("📊 " if active else "📊【終了】") + data["title"][:240],
        description="\n\n".join(lines)[:4000],
        color=discord.Color.blurple() if active else discord.Color.green(),
        timestamp=datetime.now(timezone.utc),
    )
    mode = "単一選択" if data["mode"] == "single" else "複数選択"
    add = "あり" if data["allow_add"] else "なし"
    embed.add_field(name="投票方式", value=mode, inline=True)
    embed.add_field(name="投票人数", value=f"{total}人", inline=True)
    embed.add_field(name="選択肢の追加", value=add, inline=True)
    if active:
        embed.add_field(name="締切", value=f"<t:{int(data['end_at'])}:F>（<t:{int(data['end_at'])}:R>）", inline=False)
    else:
        embed.set_footer(text="投票は終了しました")
    return embed


async def fetch_message(bot, data):
    channel = bot.get_channel(int(data["channel_id"]))
    if channel is None:
        try:
            channel = await bot.fetch_channel(int(data["channel_id"]))
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            return None
    try:
        return await channel.fetch_message(int(data["message_id"]))
    except (discord.NotFound, discord.Forbidden, discord.HTTPException):
        return None


async def refresh_message(bot, vid):
    data = votes.get(vid)
    if not data:
        return
    msg = await fetch_message(bot, data)
    if msg:
        try:
            await msg.edit(embed=make_embed(data), view=VoteView(bot, vid, disabled=data["status"] != "active"))
        except discord.HTTPException:
            traceback.print_exc()


async def finish_vote(bot, vid):
    async with lock_for(vid):
        data = votes.get(vid)
        if not data or data.get("status") != "active":
            return
        data["status"] = "finished"
        data["finished_at"] = datetime.now(timezone.utc).isoformat()
        save_data()
    await refresh_message(bot, vid)


async def timer_task(bot, vid):
    data = votes.get(vid)
    if not data or data.get("status") != "active":
        return
    await asyncio.sleep(max(0, float(data["end_at"]) - datetime.now(timezone.utc).timestamp()))
    await finish_vote(bot, vid)


class AddOptionModal(discord.ui.Modal):
    def __init__(self, bot, vid):
        super().__init__(title="選択肢を追加")
        self.bot, self.vid = bot, vid
        self.option = discord.ui.TextInput(label="追加する選択肢", max_length=100, placeholder="選択肢を入力")
        self.add_item(self.option)

    async def on_submit(self, interaction):
        data = votes.get(self.vid)
        if not data or data.get("status") != "active" or not data.get("allow_add"):
            await interaction.response.send_message("この投票では選択肢を追加できないよ。", ephemeral=True)
            return
        async with lock_for(self.vid):
            data = votes.get(self.vid)
            uid = str(interaction.user.id)
            used = int(data.get("added_by", {}).get(uid, 0))
            if used >= int(data["max_add_per_user"]):
                await interaction.response.send_message("あなたの選択肢追加上限に達しているよ。", ephemeral=True)
                return
            value = str(self.option.value).strip()
            if not value:
                await interaction.response.send_message("選択肢を入力してね。", ephemeral=True)
                return
            if len(data["options"]) >= 25:
                await interaction.response.send_message("選択肢は最大25個までだよ。", ephemeral=True)
                return
            if any(x.casefold() == value.casefold() for x in data["options"]):
                await interaction.response.send_message("同じ選択肢が既にあるよ。", ephemeral=True)
                return
            data["options"].append(value)
            data.setdefault("added_by", {})[uid] = used + 1
            save_data()
        await interaction.response.send_message("選択肢を追加したよ！", ephemeral=True)
        await refresh_message(self.bot, self.vid)


class VoteView(discord.ui.View):
    def __init__(self, bot, vid, disabled=False):
        super().__init__(timeout=None)
        self.bot, self.vid = bot, vid
        data = votes.get(vid)
        if not data:
            return
        options = data["options"]
        if options:
            select = discord.ui.Select(
                placeholder="投票する項目を選択",
                min_values=1,
                max_values=1 if data["mode"] == "single" else min(len(options), 25),
                options=[discord.SelectOption(label=x[:100], value=str(i)) for i, x in enumerate(options[:25])],
                custom_id=f"vote:select:{vid}",
                disabled=disabled,
            )
            select.callback = self.cast
            self.add_item(select)
        add_button = discord.ui.Button(
            label="選択肢を追加", emoji="➕", style=discord.ButtonStyle.secondary,
            custom_id=f"vote:add:{vid}", disabled=disabled or not data.get("allow_add"),
            row=1,
        )
        add_button.callback = self.add_option
        self.add_item(add_button)

    async def cast(self, interaction):
        data = votes.get(self.vid)
        if not data or data.get("status") != "active" or datetime.now(timezone.utc).timestamp() >= float(data["end_at"]):
            await interaction.response.send_message("この投票は終了しているよ。", ephemeral=True)
            return
        selected = [int(x) for x in interaction.data.get("values", [])]
        async with lock_for(self.vid):
            data = votes.get(self.vid)
            if not data or data.get("status") != "active":
                await interaction.response.send_message("この投票は終了しているよ。", ephemeral=True)
                return
            if any(x < 0 or x >= len(data["options"]) for x in selected):
                await interaction.response.send_message("選択肢が更新されたよ。もう一度選んでね。", ephemeral=True)
                return
            data.setdefault("ballots", {})[str(interaction.user.id)] = selected
            save_data()
        await interaction.response.send_message("投票を受け付けたよ！", ephemeral=True)
        await refresh_message(self.bot, self.vid)

    async def add_option(self, interaction):
        await interaction.response.send_modal(AddOptionModal(self.bot, self.vid))


class VoteOptionsModal(discord.ui.Modal):
    def __init__(self, bot, title, item_count, mode, allow_add, max_add, duration):
        super().__init__(title="投票項目を入力")
        self.bot = bot
        self.data = {
            "title": title, "item_count": item_count, "mode": mode,
            "allow_add": allow_add, "max_add_per_user": max_add,
            "duration": duration,
        }
        self.options_text = discord.ui.TextInput(
            label=f"選択肢を{item_count}個入力（1行に1つ）",
            style=discord.TextStyle.paragraph,
            placeholder="例：\n寿司\nラーメン\nカレー",
            max_length=4000,
        )
        self.add_item(self.options_text)

    async def on_submit(self, interaction):
        options = [x.strip() for x in str(self.options_text.value).splitlines() if x.strip()]
        if len(options) != self.data["item_count"]:
            await interaction.response.send_message(f"選択肢をちょうど{self.data['item_count']}個入力してね。", ephemeral=True)
            return
        if len({x.casefold() for x in options}) != len(options):
            await interaction.response.send_message("同じ選択肢は登録できないよ。", ephemeral=True)
            return
        vid = secrets.token_hex(5)
        now = datetime.now(timezone.utc).timestamp()
        data = {
            "id": vid, "guild_id": str(interaction.guild_id),
            "channel_id": str(interaction.channel_id), "message_id": None,
            "host_id": str(interaction.user.id), "title": self.data["title"],
            "options": options, "mode": self.data["mode"],
            "allow_add": self.data["allow_add"],
            "max_add_per_user": self.data["max_add_per_user"],
            "added_by": {}, "ballots": {}, "status": "active",
            "end_at": now + self.data["duration"], "created_at": now,
        }
        votes[vid] = data
        save_data()
        message = await interaction.channel.send(embed=make_embed(data), view=VoteView(self.bot, vid))
        data["message_id"] = str(message.id)
        save_data()
        tasks[vid] = asyncio.create_task(timer_task(self.bot, vid))
        await interaction.response.send_message("投票を作成したよ！", ephemeral=True)


def setup_vote_feature(bot):
    group = app_commands.Group(name="vote", description="投票を作成する")

    @group.command(name="create", description="投票を作成する")
    @app_commands.describe(
        title="投票タイトル",
        item_count="最初に用意する選択肢の数（2〜25）",
        mode="単一選択または複数選択",
        allow_add="参加者が選択肢を追加できるか",
        max_add_per_user="1人あたりの追加可能数（追加ON時）",
        duration="投票時間（例：30m、2h、1d）",
    )
    @app_commands.choices(mode=[
        app_commands.Choice(name="単一選択", value="single"),
        app_commands.Choice(name="複数選択", value="multiple"),
    ])
    async def create_vote(
        interaction: discord.Interaction,
        title: app_commands.Range[str, 1, 240],
        item_count: app_commands.Range[int, 2, 25],
        mode: app_commands.Choice[str],
        allow_add: bool,
        duration: str,
        max_add_per_user: app_commands.Range[int, 1, 25] = 1,
    ):
        if interaction.guild_id is None:
            await interaction.response.send_message("サーバー内で使ってね。", ephemeral=True)
            return
        seconds = parse_duration(duration)
        if seconds is None:
            await interaction.response.send_message("時間は 30m / 2h / 1d の形式で、1分〜7日で指定してね。", ephemeral=True)
            return
        await interaction.response.send_modal(
            VoteOptionsModal(bot, title, item_count, mode.value, allow_add, max_add_per_user, seconds)
        )

    bot.tree.add_command(group)

    async def restore_votes():
        global restored
        if restored:
            return
        restored = True
        for vid, data in list(votes.items()):
            if data.get("status") != "active":
                continue
            if datetime.now(timezone.utc).timestamp() >= float(data.get("end_at", 0)):
                await finish_vote(bot, vid)
                continue
            bot.add_view(VoteView(bot, vid))
            if not tasks.get(vid) or tasks[vid].done():
                tasks[vid] = asyncio.create_task(timer_task(bot, vid))

    bot.add_listener(restore_votes, "on_ready")
