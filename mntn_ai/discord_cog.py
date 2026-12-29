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
from mntn_ai.dialogue import load_history, save_history
from mntn_ai.training_memory import set_consent, save_candidate, get_training_status
try:
    from mntn_ai.inference import generate_model_reply
except Exception:
    generate_model_reply = None

log = logging.getLogger("mntn_ai.discord")
_TABLE_READY = False
_CHANNEL_CACHE = {}
_PRIVATE_TABLE_READY = False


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




def _ensure_private_table():
    global _PRIVATE_TABLE_READY
    if _PRIVATE_TABLE_READY:
        return
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS mntn_ai_private_chats (
                    channel_id TEXT PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
            """)
    _PRIVATE_TABLE_READY = True


def _save_private_chat(guild_id: int, channel_id: int, user_id: int):
    _ensure_private_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                INSERT INTO mntn_ai_private_chats (channel_id, guild_id, user_id, created_at)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (channel_id) DO UPDATE SET
                    guild_id = EXCLUDED.guild_id, user_id = EXCLUDED.user_id
            """, (str(channel_id), str(guild_id), str(user_id),
                  datetime.now(timezone.utc).isoformat()))


def _get_private_chat(channel_id: int):
    _ensure_private_table()
    with connect() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT guild_id, user_id FROM mntn_ai_private_chats WHERE channel_id = %s",
                (str(channel_id),),
            )
            row = cursor.fetchone()
    return (int(row[0]), int(row[1])) if row else None


class NewAIChatView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=900)
        self.cog = cog

    @discord.ui.button(label="新規チャット", style=discord.ButtonStyle.primary,
                       emoji="💬", custom_id="mntn_ai:new_private_chat")
    async def new_chat(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or not isinstance(interaction.user, discord.Member):
            await interaction.response.send_message("サーバー内で押してね。", ephemeral=True)
            return
        guild = interaction.guild
        me = guild.me
        if me is None or not me.guild_permissions.manage_channels:
            await interaction.response.send_message(
                "個人チャットを作るには、Botに「チャンネルの管理」権限が必要だよ。",
                ephemeral=True,
            )
            return
        await interaction.response.defer(ephemeral=True, thinking=True)
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True
            ),
            me: discord.PermissionOverwrite(
                view_channel=True, send_messages=True, read_message_history=True,
                manage_channels=True
            ),
        }
        try:
            channel = await guild.create_text_channel(
                name=f"mntn-chat-{interaction.user.name}"[:90],
                overwrites=overwrites,
                category=interaction.channel.category if isinstance(interaction.channel, discord.TextChannel) else None,
                topic=f"MNTN AI private chat for user {interaction.user.id}",
                reason=f"Private MNTN AI chat requested by {interaction.user}",
            )
            await asyncio.to_thread(_save_private_chat, guild.id, channel.id, interaction.user.id)
            await channel.send(
                f"{interaction.user.mention}、ここは君とMNTN AIだけの個人チャットだよ。\n"
                "このチャンネルにメッセージを送ると会話できるよ。",
                allowed_mentions=discord.AllowedMentions(users=True),
            )
            await interaction.followup.send(
                f"個人チャットを作ったよ：{channel.mention}", ephemeral=True
            )
        except Exception:
            log.exception("Failed to create a private MNTN AI chat")
            await interaction.followup.send(
                "個人チャットを作れなかったよ。Botのチャンネル管理権限とDB接続を確認してね。",
                ephemeral=True,
            )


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


    @ai.command(name="training", description="会話をMNTN AIの学習候補として保存する設定")
    @app_commands.describe(enabled="Trueで保存に同意、Falseで停止")
    async def training_consent(self, interaction: discord.Interaction, enabled: bool):
        try:
            await asyncio.to_thread(set_consent, interaction.user.id, enabled)
        except Exception as exc:
            log.exception("Failed to update MNTN training consent")
            message = "設定を保存できなかったよ。データベース接続を確認してね。"
            try:
                if interaction.response.is_done():
                    await interaction.followup.send(message, ephemeral=True)
                else:
                    await interaction.response.send_message(message, ephemeral=True)
            except discord.HTTPException:
                log.exception("Could not send MNTN training consent error response")
            return
        if enabled:
            text = ("同意を保存したよ。これからの会話は学習候補として保存されるよ。"
                    "自動で学習には使わず、確認してから追加する仕組みだよ。")
        else:
            text = "会話の学習候補への保存を停止したよ。これ以降は保存しないよ。"
        await interaction.response.send_message(text, ephemeral=True)


    @ai.command(name="training_status", description="MNTN AIの学習保存状況を確認")
    async def training_status(self, interaction: discord.Interaction):
        try:
            status = await asyncio.to_thread(get_training_status, interaction.user.id)
        except Exception:
            log.exception("Failed to read MNTN training status")
            await interaction.response.send_message(
                "学習状況を取得できなかったよ。データベース接続を確認してね。",
                ephemeral=True,
            )
            return
        consent_text = "有効" if status["enabled"] else "無効"
        await interaction.response.send_message(
            "**MNTN AI 学習状況**\\n"
            f"会話の保存同意：{consent_text}\\n"
            f"確認待ちの学習候補：{status['pending']}件\\n"
            "※候補はまだモデルに学習されていないよ。内容を確認してから学習データに追加する仕組みだよ。",
            ephemeral=True,
        )


    @ai.command(name="panel", description="MNTN AIの個人チャットパネルを表示")
    async def ai_panel(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で実行してね。", ephemeral=True)
            return
        embed = discord.Embed(
            title="MNTN AI",
            description="ボタンを押すと、君だけが見られる個人チャットを作成するよ。\n"
                        "作成したチャンネルでMNTN AIと自由に会話できるよ。",
            color=discord.Color.blurple(),
        )
        await interaction.response.send_message(embed=embed, view=NewAIChatView(self))


    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        if message.content.startswith(("/", "!", ".")):
            return
        content = message.content.strip()
        if not content:
            return

        # Private chats are isolated per user and channel.
        try:
            private_chat = await asyncio.to_thread(_get_private_chat, message.channel.id)
        except Exception:
            private_chat = None
        if private_chat:
            guild_id, owner_id = private_chat
            if message.author.id != owner_id:
                return
            scope_id = f"private:{guild_id}:{message.channel.id}:{owner_id}"
        else:
            try:
                channel_id = await asyncio.to_thread(_get_channel, message.guild.id)
            except Exception:
                return
            if channel_id != message.channel.id:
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
                    prefix = "前に調べて覚えた内容だよ。\\n" if item.get("cached") else "調べてみたよ。\\n"
                    sections = [f"{prefix}**{item['title']}**", item.get("definition", "")]
                    if item.get("categories"):
                        sections.append("**分類・特徴**： " + "、".join(item["categories"][:8]))
                    if item.get("related"):
                        sections.append("**関連する言葉**： " + "、".join(item["related"][:8]))
                    sections.append(f"出典：<{source}>")
                    reply = "\\n\\n".join(sections)
                else:
                    reply = f"「{term}」について、説明を見つけられなかったよ。別の言い方でも調べてみようか？"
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
                else:
                    log.error("MNTN scratch inference module is unavailable")
                if not reply:
                    # Honest status response while the scratch model is still
                    # untrained or its checkpoint is unavailable. This is not
                    # a simulated conversational template.
                    log.warning("MNTN has no usable trained checkpoint")
                    reply = (
                        "今はまだ学習済みモデルを読み込めていないよ。"
                        "会話の内容を理解して返す準備ができていないんだ。"
                        "学習が終わるまでは、適当な返事でごまかさないようにしているよ。"
                    )

            history.append({"role": "user", "content": content})
            history.append({"role": "assistant", "content": reply[:1500]})
            try:
                await asyncio.to_thread(save_history, scope_id, history)
            except Exception:
                log.exception("Failed to save MNTN dialogue history")
            try:
                await asyncio.to_thread(
                    save_candidate, message.author.id, message.guild.id,
                    message.channel.id, history,
                )
            except Exception:
                log.exception("Failed to save consented MNTN training candidate")
            await message.reply(
                reply, mention_author=False,
                allowed_mentions=discord.AllowedMentions.none(),
            )



async def setup(bot: commands.Bot):
    await bot.add_cog(MNTNAICog(bot))
