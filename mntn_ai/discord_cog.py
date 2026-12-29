"""MNTN AI Discord integration with a persistent, API-key-free knowledge lookup."""
import asyncio
import re
import logging
from datetime import datetime, timezone

import discord
from discord import app_commands
from discord.ext import commands

from database import connect
from mntn_ai.knowledge import extract_term, learn_term
from mntn_ai.dialogue import generate_reply, load_history, save_history
try:
    from mntn_ai.inference import generate_model_reply
except Exception:
    generate_model_reply = None

log = logging.getLogger("mntn_ai.discord")
_TABLE_READY = False
_CHANNEL_CACHE = {}


def _ensure_table():
    global _TABLE_READY
    if _TABLE_READY:
        return
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mntn_ai_guild_settings (
                    guild_id TEXT PRIMARY KEY,
                    channel_id TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at TEXT NOT NULL
                )
            """)
    _TABLE_READY = True


def _save_channel(guild_id: int, channel_id: int):
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO mntn_ai_guild_settings
                    (guild_id, channel_id, enabled, updated_at)
                VALUES (%s, %s, 1, %s)
                ON CONFLICT (guild_id) DO UPDATE SET
                    channel_id = EXCLUDED.channel_id,
                    enabled = 1,
                    updated_at = EXCLUDED.updated_at
            """, (str(guild_id), str(channel_id), datetime.now(timezone.utc).isoformat()))
    _CHANNEL_CACHE[int(guild_id)] = int(channel_id)


def _get_channel(guild_id: int):
    if int(guild_id) in _CHANNEL_CACHE:
        return _CHANNEL_CACHE[int(guild_id)]
    _ensure_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT channel_id FROM mntn_ai_guild_settings WHERE guild_id = %s AND enabled = 1",
                (str(guild_id),),
            )
            row = cursor.fetchone()
    channel_id = int(row[0]) if row else None
    _CHANNEL_CACHE[int(guild_id)] = channel_id
    return channel_id


def make_reply(message: str, username: str) -> str:
    text = re.sub(r"\s+", " ", message).strip()
    lowered = text.lower()
    if re.search(r"(こんにちは|こんちは|こんばんは|おはよう|やあ|hello|hi\b)", lowered):
        return f"こんにちは、{username}！MNTN AIだよ。今日は何について話そうか？"
    if re.search(r"(ありがとう|ありがと|助かった|thx|thanks)", lowered):
        return "どういたしまして！ほかにも聞きたいことがあれば話してね。"
    if re.search(r"(名前|誰|なにもの)", text):
        return "僕はMNTN AI。今は会話機能の初期版で、これから独自モデルを育てていくところだよ。"
    if re.search(r"(疲れた|つかれた|眠い|ねむい)", text):
        return "おつかれさま。少し休憩するのも大事だよ。今日はどんな一日だった？"
    if re.search(r"(おやすみ|寝る|ねる)", text):
        return "おやすみ！ゆっくり休んでね。"
    if len(text) <= 12:
        return f"「{text}」だね。もう少し聞かせて！"
    return "聞いてるよ。今の話でもう少し詳しく知りたいところがあるんだけど、どこから掘り下げようか？"


class MNTNAICog(commands.Cog):
    ai = app_commands.Group(name="ai", description="MNTN AIの設定")

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @ai.command(name="setup", description="このサーバーでMNTN AIが返信するチャンネルを設定")
    @app_commands.describe(channel="MNTN AIを有効にするテキストチャンネル")
    @app_commands.checks.has_permissions(manage_guild=True)
    async def setup_ai(self, interaction: discord.Interaction, channel: discord.TextChannel):
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で実行してね。", ephemeral=True)
            return
        if not channel.permissions_for(interaction.guild.me).send_messages:
            await interaction.response.send_message(
                "そのチャンネルにメッセージを送信する権限がないよ。", ephemeral=True
            )
            return
        try:
            await asyncio.to_thread(_save_channel, interaction.guild.id, channel.id)
        except Exception:
            await interaction.response.send_message(
                "設定を保存できなかったよ。データベース接続を確認してね。", ephemeral=True
            )
            raise
        await interaction.response.send_message(
            f"設定完了！ {channel.mention} でMNTN AIが会話に返信するよ。\n"
            "チャンネル内の通常メッセージに自動返信する設定だよ。",
            ephemeral=True,
        )

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        if message.content.startswith(("/", "!", ".")):
            return
        try:
            channel_id = await asyncio.to_thread(_get_channel, message.guild.id)
        except Exception:
            return
        if channel_id != message.channel.id:
            return
        content = message.content.strip()
        if not content:
            return
        scope_id = f"{message.guild.id}:{message.channel.id}:{message.author.id}"
        try:
            history = await asyncio.to_thread(load_history, scope_id)
        except Exception:
            history = []

        async with message.channel.typing():
            term = extract_term(content)
            if term:
                try:
                    item = await asyncio.to_thread(learn_term, term)
                except Exception:
                    item = None
                if item:
                    source = item["source_url"]
                    prefix = "前に調べて覚えた内容だよ。\n" if item.get("cached") else "調べてみたよ。\n"
                    categories = item.get("categories", [])
                    related = item.get("related", [])
                    sections = [f"{prefix}**{item['title']}**", item.get("definition", "")]
                    if categories:
                        sections.append("**分類・特徴**： " + "、".join(categories[:8]))
                    if related:
                        sections.append("**関連する言葉**： " + "、".join(related[:8]))
                    sections.append(f"出典：<{source}>")
                    reply = "\n\n".join(sections)
                    await message.reply(
                        reply, mention_author=False,
                        allowed_mentions=discord.AllowedMentions.none(),
                    )
                    return
                reply = f"「{term}」について、信頼できる説明を見つけられなかったよ。別の言い方でも調べてみようか？"
            else:
                model_history = history + [{"role": "user", "content": content}]
                reply = None
                if generate_model_reply is not None:
                    try:
                        reply = await asyncio.to_thread(generate_model_reply, model_history)
                        if reply:
                            log.info("MNTN generated a reply with the scratch model")
                        else:
                            log.warning("MNTN scratch model returned no usable reply; using dialogue fallback")
                    except Exception:
                        log.exception("MNTN scratch model inference failed; using dialogue fallback")
                        reply = None
                else:
                    log.error("MNTN scratch inference module is unavailable")
                if not reply:
                    reply = generate_reply(content, message.author.display_name, history)

            history.append({"role": "user", "content": content})
            history.append({"role": "assistant", "content": reply[:1500]})
            try:
                await asyncio.to_thread(save_history, scope_id, history)
            except Exception:
                pass
            await message.reply(
                reply, mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )


async def setup(bot: commands.Bot):
    await bot.add_cog(MNTNAICog(bot))
