import re
import asyncio
import psycopg2
import discord
from discord import app_commands
from discord.ext import commands

OWNER_ID = 1325449934236942392
OWO_BOT_ID = 408785106942164992
GUILD_ID = 1553043298023637122
MENTION_RE = re.compile(r"<@!?(\d+)>")
AMOUNT_RE = re.compile(r"(\d[\d,]*)\s*cowoncy", re.IGNORECASE)

def db():
    from os import environ
    return psycopg2.connect(environ["DATABASE_URL"], connect_timeout=10)

def get_web_owo_balance(user_id):
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s", (str(user_id),))
            row = cur.fetchone()
            return int(row[0]) if row else 0

def ensure_tables():
    with db() as conn:
        with conn.cursor() as cur:
            cur.execute("""
                CREATE TABLE IF NOT EXISTS web_owo_balances (
                    user_id TEXT PRIMARY KEY,
                    balance BIGINT NOT NULL DEFAULT 0,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS web_owo_requests (
                    id BIGSERIAL PRIMARY KEY,
                    guild_id TEXT NOT NULL,
                    channel_id TEXT UNIQUE NOT NULL,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('deposit','withdraw')),
                    amount BIGINT NOT NULL CHECK (amount > 0),
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
                CREATE TABLE IF NOT EXISTS web_owo_transactions (
                    external_message_id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    amount BIGINT NOT NULL,
                    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)

def extract_text(message):
    parts = [message.content or ""]
    for embed in message.embeds:
        parts.extend([embed.title or "", embed.description or ""])
        if embed.footer and embed.footer.text:
            parts.append(embed.footer.text)
        for field in embed.fields:
            parts.extend([field.name or "", field.value or ""])
    return " ".join(parts)

class AmountModal(discord.ui.Modal):
    def __init__(self, kind):
        super().__init__(title="OWO 入金申請" if kind == "deposit" else "OWO 出金申請")
        self.kind = kind
        self.amount = discord.ui.TextInput(
            label="数量（出金は all で全額）", placeholder="例：100 / all", min_length=1, max_length=12
        )
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        raw = str(self.amount.value).replace(",", "").strip().lower()
        if self.kind == "withdraw" and raw == "all":
            amount = get_web_owo_balance(interaction.user.id)
            if amount <= 0:
                await interaction.response.send_message("出金できるOWOスコアがありません。", ephemeral=True)
                return
        else:
            if not raw.isdigit() or int(raw) <= 0 or int(raw) > 2_000_000_000:
                await interaction.response.send_message("1以上の整数、または出金時は all を入力してね。", ephemeral=True)
                return
            amount = int(raw)
        if interaction.guild is None:
            await interaction.response.send_message("サーバー内で操作してね。", ephemeral=True)
            return
        ensure_tables()
        guild = interaction.guild
        overwrites = {
            guild.default_role: discord.PermissionOverwrite(view_channel=False),
            interaction.user: discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True),
        }
        owner = guild.get_member(OWNER_ID)
        if owner:
            overwrites[owner] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        if guild.me:
            overwrites[guild.me] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
        channel = await guild.create_text_channel(
            name=f"owo-{ 'in' if self.kind == 'deposit' else 'out' }-{interaction.user.id}",
            overwrites=overwrites,
            topic=f"web_owo:{self.kind}:{interaction.user.id}:{amount}",
            reason="OWOスコア申請の専用チャンネル",
        )
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO web_owo_requests (guild_id, channel_id, user_id, kind, amount)
                    VALUES (%s,%s,%s,%s,%s)
                """, (str(guild.id), str(channel.id), str(interaction.user.id), self.kind, amount))
        if self.kind == "deposit":
            instructions = (
                f"{interaction.user.mention} の入金申請：**{amount:,} cowoncy**\n"
                f"このチャンネルで次のコマンドを実行してね：\n"
                f"`OWO GIVE <@{OWNER_ID}> {amount}`\n"
                "OWO Botの確認画面が出たら、必ず本人が✅ Confirmを押してね。Confirm後の送金完了メッセージを確認できた場合だけ加算するよ。送信前・確認待ち・Declined・Cancelでは一切加算しない。"
            )
        else:
            instructions = (
                f"{interaction.user.mention} の出金申請：**{amount:,} OWOスコア**\n"
                f"現在のWeb OWO残高を確認し、オーナーがこのチャンネルで\n"
                f"`OWO GIVE {interaction.user.mention} {amount}`\n"
                "を実行。OWO Botの完了メッセージが確認できた場合のみ、Web残高から同数を差し引くよ。"
            )
        await channel.send(instructions)
        await interaction.response.send_message(f"申請チャンネルを作成したよ：{channel.mention}", ephemeral=True)

class OwoPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="入金", style=discord.ButtonStyle.success, custom_id="webowo:deposit")
    async def deposit(self, interaction, button):
        await interaction.response.send_modal(AmountModal("deposit"))

    @discord.ui.button(label="出金", style=discord.ButtonStyle.secondary, custom_id="webowo:withdraw")
    async def withdraw(self, interaction, button):
        await interaction.response.send_modal(AmountModal("withdraw"))

class OwoDeposit(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="owo_panel", description="Web OWOの入金・出金パネルを設置")
    async def owo_panel(self, interaction: discord.Interaction):
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("オーナー専用コマンドだよ。", ephemeral=True)
            return
        ensure_tables()
        embed = discord.Embed(
            title="OWO SCORE",
            description=(
                "Mbot Web専用スコアの入金・出金申請パネルです。\n"
                "DiscordのOWO BotのcowoncyとWeb側のOWOスコアは別管理です。\n"
                "OWO BotのConfirm後に届く送金完了メッセージだけを照合して数量を反映します。"
            ),
            color=discord.Color.dark_grey(),
        )
        await interaction.followup.send(embed=embed, view=OwoPanel(), ephemeral=False)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.id != OWO_BOT_ID or not message.guild:
            return
        ensure_tables()
        text = extract_text(message)
        normalized = re.sub(r"\\s+", " ", text).strip().lower()

        # OwO first posts a confirmation prompt. That is NOT a completed transfer.
        # Credit only after the bot posts its final successful-transfer response.
        failure_markers = (
            "declined the transaction", "cancelled the transaction",
            "canceled the transaction", "transaction declined",
            "transaction cancelled", "transaction canceled",
            "are about to give", "to confirm this transaction",
            "click ✅ confirm", "click ❌ cancel",
        )
        success_markers = (
            "successfully gave", "successfully sent",
            "successfully transferred", "has given",
            "gave you", "gave <@", "sent you",
        )
        if any(marker in normalized for marker in failure_markers):
            return
        if not any(marker in normalized for marker in success_markers):
            return

        match = AMOUNT_RE.search(text)
        mentions = [int(x) for x in MENTION_RE.findall(text)]
        if not match or len(mentions) < 2:
            return
        amount = int(match.group(1).replace(",", ""))
        sender, recipient = mentions[0], mentions[1]
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT id, user_id, kind, amount, status
                    FROM web_owo_requests
                    WHERE channel_id=%s AND status='pending'
                    ORDER BY id DESC LIMIT 1
                    FOR UPDATE
                """, (str(message.channel.id),))
                req = cur.fetchone()
                if not req:
                    return
                req_id, user_id, kind, requested, status = req
                expected = (sender == int(user_id) and recipient == OWNER_ID) if kind == "deposit" else (sender == OWNER_ID and recipient == int(user_id))
                if not expected or amount != int(requested):
                    return
                cur.execute("""
                    INSERT INTO web_owo_transactions (external_message_id,user_id,kind,amount)
                    VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
                    RETURNING external_message_id
                """, (str(message.id), user_id, kind, amount))
                if cur.fetchone() is None:
                    return
                if kind == "deposit":
                    cur.execute("""
                        INSERT INTO web_owo_balances (user_id,balance)
                        VALUES (%s,%s)
                        ON CONFLICT (user_id) DO UPDATE SET
                          balance=web_owo_balances.balance + EXCLUDED.balance,
                          updated_at=NOW()
                    """, (user_id, amount))
                else:
                    cur.execute("""
                        UPDATE web_owo_balances SET balance=balance-%s, updated_at=NOW()
                        WHERE user_id=%s AND balance >= %s
                        RETURNING balance
                    """, (amount, user_id, amount))
                    if cur.fetchone() is None:
                        cur.execute("DELETE FROM web_owo_transactions WHERE external_message_id=%s", (str(message.id),))
                        return
                cur.execute("UPDATE web_owo_requests SET status='completed' WHERE id=%s", (req_id,))
        await message.channel.send(f"✅ OWO送金を確認。Web OWOスコア **{amount:,}** を{ '加算' if kind == 'deposit' else '減算' }したよ。申請は完了。")
        if kind == "deposit":
            # Keep the completion notice visible briefly, then remove the private request channel.
            await asyncio.sleep(5)
            try:
                await message.channel.delete(reason="OWO入金とWebスコア加算が正常に完了したため")
            except discord.Forbidden:
                await message.channel.send("⚠️ 入金は完了したけど、チャンネル削除権限がないため手動削除が必要です。")
            except discord.HTTPException:
                pass

async def setup(bot):
    ensure_tables()
    await bot.add_cog(OwoDeposit(bot))
    bot.add_view(OwoPanel())
