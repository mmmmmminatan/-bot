import re
import asyncio
from database import connect
import discord
from discord import app_commands
from discord.ext import commands

OWNER_ID = 1325449934236942392
OWO_BOT_ID = 408785106942164992
GUILD_ID = 1553043298023637122
BANKER_ROLE_NAME = "BANKER・バンカー"
WITHDRAW_LOG_CHANNEL_ID = 1559398879257038858
MENTION_RE = re.compile(r"<@!?(\d+)>")
AMOUNT_RE = re.compile(r"(\d[\d,]*)\s*cowoncy", re.IGNORECASE)
OWO_SENT_RE = re.compile(r"\bsent\s+([\d,]+)\s+cowoncy\s+to\b", re.IGNORECASE)

def db():
    return connect()

def get_web_owo_score(user_id):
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
                CREATE TABLE IF NOT EXISTS web_welcome_bonus (
                    user_id TEXT PRIMARY KEY,
                    amount BIGINT NOT NULL DEFAULT 10000000,
                    wagered BIGINT NOT NULL DEFAULT 0,
                    granted_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
            """)
            cur.execute("""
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

class BankerDeleteView(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="申請チャンネルを削除", style=discord.ButtonStyle.danger, custom_id="webowo:banker_delete_request")
    async def delete_request(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None or interaction.channel is None:
            await interaction.response.send_message("サーバー内で操作してね。", ephemeral=True)
            return
        # Delete is available only after a successful deposit has been recorded.
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT user_id, kind, status
                    FROM web_owo_requests
                    WHERE channel_id=%s
                    ORDER BY id DESC LIMIT 1
                """, (str(interaction.channel.id),))
                request_row = cur.fetchone()
        if not request_row or request_row[1] != "deposit" or request_row[2] != "completed":
            await interaction.response.send_message("入金完了が確認された申請チャンネルだけ削除できます。", ephemeral=True)
            return
        requester_id = int(request_row[0])
        role = discord.utils.get(interaction.guild.roles, name=BANKER_ROLE_NAME)
        is_banker = role is not None and role in getattr(interaction.user, "roles", [])
        if interaction.user.id != requester_id and not is_banker and interaction.user.id != OWNER_ID:
            await interaction.response.send_message("申請者本人またはBANKER・バンカーのみ削除できます。", ephemeral=True)
            return
        await interaction.response.send_message("入金完了済みの申請チャンネルを削除します。", ephemeral=True)
        try:
            await interaction.channel.delete(reason=f"OWO入金完了後の申請チャンネル削除（実行者: {interaction.user.id}）")
        except discord.Forbidden:
            await interaction.followup.send("チャンネル削除権限がありません。", ephemeral=True)
        except discord.HTTPException:
            await interaction.followup.send("チャンネルを削除できませんでした。", ephemeral=True)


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
        if self.kind == "withdraw":
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1 FROM web_welcome_bonus WHERE user_id=%s", (str(interaction.user.id),))
                    is_welcome_recipient = cur.fetchone() is not None
                    if is_welcome_recipient:
                        cur.execute("""
                            SELECT COALESCE(SUM(bet),0)
                            FROM web_game_activity
                            WHERE user_id=%s AND currency='OWO'
                        """, (str(interaction.user.id),))
                        wager_row = cur.fetchone()
                        wagered = int(wager_row[0] or 0) if wager_row else 0
            required_wager = 15_000_000
            if is_welcome_recipient and wagered < required_wager:
                await interaction.response.send_message(
                    f"初回ログイン特典の交換条件未達成です。累計ベット：{wagered:,} / {required_wager:,} OWO\n"
                    f"あと **{required_wager-wagered:,} OWO** のベットが必要です。",
                    ephemeral=True,
                )
                return
        if self.kind == "withdraw" and raw == "all":
            amount = get_web_owo_score(interaction.user.id)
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
        banker_role = discord.utils.get(guild.roles, name=BANKER_ROLE_NAME)
        if banker_role:
            overwrites[banker_role] = discord.PermissionOverwrite(view_channel=True, send_messages=True, read_message_history=True)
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
        if self.kind == "withdraw" and banker_role:
            await channel.send(
                f"{banker_role.mention} 出金申請が届きました。",
                allowed_mentions=discord.AllowedMentions(roles=[banker_role], users=False, everyone=False),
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


class OwoGiveModal(discord.ui.Modal):
    def __init__(self):
        super().__init__(title="OWO Web残高を加算")
        self.target = discord.ui.TextInput(
            label="加算するユーザー（IDまたはメンション）",
            placeholder="例：123456789012345678",
            min_length=5, max_length=30,
        )
        self.amount = discord.ui.TextInput(
            label="加算するOWOスコア",
            placeholder="例：10000",
            min_length=1, max_length=15,
        )
        self.add_item(self.target)
        self.add_item(self.amount)

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("オーナー専用です。", ephemeral=True)
            return
        raw_target = str(self.target.value).strip()
        mention = MENTION_RE.fullmatch(raw_target)
        target_id = int(mention.group(1) if mention else raw_target) if (mention or raw_target.isdigit()) else 0
        raw_amount = str(self.amount.value).replace(",", "").strip()
        if not target_id or target_id <= 0:
            await interaction.response.send_message("ユーザーIDまたはメンションを正しく入力してください。", ephemeral=True)
            return
        if not raw_amount.isdigit() or not (1 <= int(raw_amount) <= 2_000_000_000):
            await interaction.response.send_message("加算額は1〜2,000,000,000の整数で指定してください。", ephemeral=True)
            return
        amount = int(raw_amount)
        ensure_tables()
        try:
            with db() as conn:
                with conn.cursor() as cur:
                    cur.execute("""
                        INSERT INTO web_owo_admin_grants (interaction_id, actor_id, user_id, amount)
                        VALUES (%s,%s,%s,%s)
                        ON CONFLICT (interaction_id) DO NOTHING
                        RETURNING interaction_id
                    """, (str(interaction.id), str(interaction.user.id), str(target_id), amount))
                    if cur.fetchone() is None:
                        await interaction.response.send_message("この操作はすでに処理済みです。", ephemeral=True)
                        return
                    cur.execute("""
                        INSERT INTO web_owo_balances (user_id, balance)
                        VALUES (%s,%s)
                        ON CONFLICT (user_id) DO UPDATE SET
                            balance = web_owo_balances.balance + EXCLUDED.balance,
                            updated_at = NOW()
                        RETURNING balance
                    """, (str(target_id), amount))
                    new_score = int(cur.fetchone()[0])
        except Exception:
            await interaction.response.send_message("DB更新に失敗したため、残高は変更されていません。", ephemeral=True)
            raise

        await interaction.response.send_message(
            f"✅ <@{target_id}> に **{amount:,} OWO** を加算しました。\n"
            f"現在のWeb OWO残高：**{new_score:,} OWO**",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        log_channel = interaction.guild.get_channel(WITHDRAW_LOG_CHANNEL_ID) if interaction.guild else None
        if log_channel:
            embed = discord.Embed(title="OWO管理者加算", color=discord.Color.green())
            embed.add_field(name="対象ユーザー", value=f"<@{target_id}> (\`{target_id}\`)", inline=False)
            embed.add_field(name="加算量", value=f"{amount:,} OWO", inline=True)
            embed.add_field(name="加算後残高", value=f"{new_score:,} OWO", inline=True)
            embed.add_field(name="実行者", value=interaction.user.mention, inline=False)
            try:
                await log_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            except (discord.Forbidden, discord.HTTPException):
                pass


class OwoGivePanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="OWOを加算", style=discord.ButtonStyle.success, custom_id="webowo:admin_give")
    async def give(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("このパネルは管理者専用です。", ephemeral=True)
            return
        await interaction.response.send_modal(OwoGiveModal())


owo_group = app_commands.Group(name="owo", description="OWOスコア管理")
owo_give_group = app_commands.Group(name="give", description="Web OWOスコアの管理者加算")


@owo_give_group.command(name="panel", description="管理者専用OWO加算パネルを設置")
async def owo_give_panel(interaction: discord.Interaction):
    if interaction.user.id != OWNER_ID:
        await interaction.response.send_message("オーナー専用コマンドです。", ephemeral=True)
        return
    ensure_tables()
    embed = discord.Embed(
        title="OWO GIVE PANEL",
        description=(
            "ボタンから対象ユーザーと加算するOWOスコアを指定できます。\\n"
            "これはWeb専用スコアへの管理者加算で、外部OWO送金は発生しません。"
        ),
        color=discord.Color.gold(),
    )
    await interaction.response.send_message(embed=embed, view=OwoGivePanel())


owo_group.add_command(owo_give_group)

class OwoDeposit(commands.Cog):
    def __init__(self, bot):
        self.bot = bot

    @app_commands.command(name="owo_panel", description="Web OWOの入金・出金パネルを設置")
    async def owo_panel(self, interaction: discord.Interaction):
        if interaction.user.id != OWNER_ID:
            await interaction.response.send_message("オーナー専用コマンドだよ。", ephemeral=True)
            return
        # Defer immediately because database initialization can exceed Discord's
        # 3-second initial interaction response window.
        await interaction.response.defer(thinking=True)
        try:
            ensure_tables()
        except Exception as exc:
            print(f"[OWO PANEL ERROR] ensure_tables failed: {exc!r}")
            await interaction.followup.send(
                "パネルの準備中にデータベースエラーが発生しました。時間をおいて再試行してください。",
                ephemeral=True,
            )
            return
        embed = discord.Embed(
            title="OWO SCORE",
            description=(
                "Mbot Web専用スコアの入金・出金申請パネルです。\\n"
                "DiscordのOWO BotのcowoncyとWeb側のOWOスコアは別管理です。\\n"
                "OWO BotのConfirm後に届く送金完了メッセージだけを照合して数量を反映します。"
            ),
            color=discord.Color.dark_grey(),
        )
        await interaction.followup.send(embed=embed, view=OwoPanel(), ephemeral=False)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        await self.process_owo_message(message)

    @commands.Cog.listener()
    async def on_message_edit(self, before: discord.Message, after: discord.Message):
        # Some OwO confirmations are edited into their final success response.
        if after.author.id == OWO_BOT_ID:
            await self.process_owo_message(after)

    async def recover_pending(self):
        """Re-check recent OwO Bot confirmations in pending request channels after restart."""
        ensure_tables()
        with db() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT guild_id, channel_id
                    FROM web_owo_requests
                    WHERE status='pending'
                    ORDER BY id ASC
                """)
                pending = cur.fetchall()
        for guild_id, channel_id in pending:
            guild = self.bot.get_guild(int(guild_id))
            if guild is None:
                continue
            channel = guild.get_channel(int(channel_id))
            if channel is None:
                try:
                    channel = await self.bot.fetch_channel(int(channel_id))
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    continue
            try:
                async for old_message in channel.history(limit=100, oldest_first=True):
                    if old_message.author.id == OWO_BOT_ID:
                        await self.process_owo_message(old_message)
            except (discord.Forbidden, discord.HTTPException, AttributeError):
                continue

    async def process_owo_message(self, message: discord.Message):
        if message.author.id != OWO_BOT_ID or not message.guild:
            return
        ensure_tables()
        text = extract_text(message)
        normalized = re.sub(r"\s+", " ", text).strip().lower()
        print(f"[OWO MESSAGE] id={message.id} channel={message.channel.id} text={normalized[:500]}")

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
            # OwO's standard completion text is: "sent 41,000 cowoncy to @user".
            "sent ",
        )
        if any(marker in normalized for marker in failure_markers):
            return
        # OwO completion message format: "sent 41,000 cowoncy to @recipient".
        # Do not accept a confirmation prompt or unrelated text containing an amount.
        sent_match = OWO_SENT_RE.search(text)
        has_success_phrase = bool(sent_match) or any(
            marker in normalized for marker in success_markers
        )
        if not has_success_phrase:
            return

        match = sent_match or AMOUNT_RE.search(text)
        mentions = list(dict.fromkeys(
            [int(x) for x in MENTION_RE.findall(text)]
            + [int(user.id) for user in getattr(message, "mentions", [])]
        ))
        if not match or not mentions:
            print(f"[OWO VERIFY SKIP] no amount/mentions message={message.id}")
            return
        amount = int(match.group(1).replace(",", ""))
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
                # OwO's final "sent N cowoncy to @recipient" message normally
                # contains only the recipient mention. In a private request
                # channel, the pending request determines the other party.
                if len(mentions) == 1:
                    recipient = mentions[0]
                    sender = int(user_id) if kind == "deposit" else OWNER_ID
                else:
                    sender, recipient = mentions[0], mentions[1]
                expected = (
                    sender == int(user_id) and recipient == OWNER_ID
                    if kind == "deposit"
                    else sender == OWNER_ID and recipient == int(user_id)
                )
                if not expected or amount != int(requested):
                    print(
                        f"[OWO VERIFY MISMATCH] channel={message.channel.id} "
                        f"kind={kind} amount={amount} requested={requested} "
                        f"mentions={mentions}"
                    )
                    return
                cur.execute("""
                    INSERT INTO web_owo_transactions (external_message_id,user_id,kind,amount)
                    VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING
                    RETURNING external_message_id
                """, (str(message.id), user_id, kind, amount))
                if cur.fetchone() is None:
                    return
                if kind == "withdraw":
                    cur.execute("""
                        SELECT COALESCE(SUM(bet),0)
                        FROM web_game_activity
                        WHERE user_id=%s AND currency='OWO'
                    """, (user_id,))
                    wager_row = cur.fetchone()
                    wagered = int(wager_row[0] or 0) if wager_row else 0
                    if wagered < 15_000_000:
                        cur.execute("DELETE FROM web_owo_transactions WHERE external_message_id=%s", (str(message.id),))
                        await message.channel.send(
                            f"❌ 出金条件未達成：累計ベット {wagered:,} / 15,000,000 OWO。"
                            f"あと {15_000_000-wagered:,} OWO のベットが必要です。"
                        )
                        return
                if kind == "deposit":
                    cur.execute("""
                        INSERT INTO web_owo_balances (user_id,balance)
                        VALUES (%s,%s)
                        ON CONFLICT (user_id) DO UPDATE SET
                          balance=web_owo_balances.balance + EXCLUDED.balance,
                          updated_at=NOW()
                    """, (user_id, amount))
                    cur.execute("SELECT balance FROM web_owo_balances WHERE user_id=%s", (user_id,))
                    remaining_score = int(cur.fetchone()[0])
                else:
                    cur.execute("""
                        UPDATE web_owo_balances SET balance=balance-%s, updated_at=NOW()
                        WHERE user_id=%s AND balance >= %s
                        RETURNING balance
                    """, (amount, user_id, amount))
                    score_row = cur.fetchone()
                    if score_row is None:
                        cur.execute("DELETE FROM web_owo_transactions WHERE external_message_id=%s", (str(message.id),))
                        return
                    remaining_score = int(score_row[0])
                cur.execute("UPDATE web_owo_requests SET status='completed' WHERE id=%s", (req_id,))
        if kind == "deposit":
            await message.channel.send(
                f"✅ OWO送金を確認。Web OWOスコア **{amount:,}** を加算しました。\n"
                "Webへの移行が完了しました。申請チャンネルを削除する場合はBANKER・バンカーが下のボタンを押してください。",
                view=BankerDeleteView(),
            )
        else:
            log_channel = message.guild.get_channel(WITHDRAW_LOG_CHANNEL_ID)
            if log_channel is None:
                try:
                    log_channel = await message.guild.fetch_channel(WITHDRAW_LOG_CHANNEL_ID)
                except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                    log_channel = None
            log_sent = False
            if log_channel is not None:
                member = message.guild.get_member(int(user_id))
                user_mention = member.mention if member else "<@" + str(user_id) + ">"
                embed = discord.Embed(
                    title="OWO出金実績",
                    description=user_mention + " のOWO出金を確認しました。",
                    color=discord.Color.gold(),
                )
                embed.add_field(name="出金したOWO数", value=f"**{amount:,} OWO**", inline=True)
                embed.add_field(name="WebのOWO残高", value=f"**{remaining_score:,} OWO**", inline=True)
                try:
                    await log_channel.send(embed=embed)
                    log_sent = True
                except (discord.Forbidden, discord.HTTPException):
                    log_sent = False
            if log_sent:
                await message.channel.send(
                    "✅ OWO送金を確認。Web OWOスコアを減算しました。\n"
                    "換金実績を記録しました。削除する場合はBANKER・バンカーが下のボタンを押してください。",
                    view=BankerDeleteView(),
                )
            else:
                await message.channel.send(
                    "⚠️ OWO送金は確認しましたが、換金実績チャンネルへの投稿に失敗しました。"
                    "投稿先チャンネルとBot権限を確認してください。削除ボタンはまだ表示していません。"
                )

async def setup(bot):
    ensure_tables()
    cog = OwoDeposit(bot)
    await bot.add_cog(cog)
    await cog.recover_pending()
    bot.add_view(OwoPanel())
    bot.add_view(BankerDeleteView())
