"""
CryptoHack Discord Bot
Tracks CryptoHack users and announces new challenge solves.
"""

import os
import time
import traceback
from collections import Counter, defaultdict
from datetime import date
from pathlib import Path
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv
import aiohttp
from typing import Optional
import asyncio

import database as db
from cryptohack_api import (
    CryptoHackAPIError, CryptoHackUser, UserNotFoundError, fetch_category_totals, fetch_user,
)
from image_generator import category_icon_path, format_solvers, generate_solve_image

load_dotenv()

# Bot configuration
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
CHECK_INTERVAL = int(os.getenv("CHECK_INTERVAL_MINUTES", "10"))
# A solve whose announcement keeps failing for a reason other than permissions
# is dropped after this many cycles, so it cannot block the queue forever.
MAX_SEND_ATTEMPTS = 5
# Announced once each when a player first gets inside them (global ranking).
RANK_TIERS = (10, 50, 100, 500, 1000, 5000, 10000)
CATEGORY_TOTALS_TTL = 12 * 3600
BACKUP_DIR = Path(__file__).parent / "backups"
BACKUPS_KEPT = 7

FOOTER_ICON = "https://cryptohack.org/static/favicon/favicon-96x96.png"
NO_PINGS = discord.AllowedMentions.none()

# Bot setup with required intents
intents = discord.Intents.default()
intents.guilds = True


def rank_tier(rank: int) -> Optional[int]:
    """Smallest tier containing this rank (1234 -> 5000), None outside the tiers."""
    if not rank or rank <= 0:
        return None
    return next((t for t in RANK_TIERS if rank <= t), None)


class CryptoHackBot(commands.Bot):
    def __init__(self):
        super().__init__(command_prefix="!", intents=intents)
        self.session: Optional[aiohttp.ClientSession] = None
        # Latest API data per CryptoHack username (lowercase) and when it was fetched,
        # so announcements and /leaderboard need no extra API call.
        self.ch_users: dict[str, CryptoHackUser] = {}
        self.fetched_at: dict[str, float] = {}
        # Global solve count per challenge name, from the latest user fetches.
        self.challenge_solves: dict[str, int] = {}
        self.category_totals: dict[str, int] = {}
        self.category_totals_at = 0.0
        # Milestone messages (level up, rank tier, category done) waiting to be posted, per guild.
        self.pending_events: defaultdict[int, list[dict]] = defaultdict(list)
        # Background loop, /refresh and /adduser all write solves: one at a time,
        # otherwise a solve can be announced twice or a new user's history spammed.
        self.check_lock = asyncio.Lock()
        self.send_failures: Counter = Counter()

    async def setup_hook(self):
        """Initialize database and start background tasks."""
        await db.init_db()
        self.session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30))
        self.check_new_solves.start()
        self.daily_backup.start()
        await self.tree.sync()
        print("Commands synced!")

    async def close(self):
        """Cleanup on shutdown."""
        self.check_new_solves.cancel()
        self.daily_backup.cancel()
        if self.session:
            await self.session.close()
        await super().close()

    async def on_ready(self):
        print(f"Logged in as {self.user} (ID: {self.user.id})")
        print(f"Checking for new solves every {CHECK_INTERVAL} minutes")
        print("------")

    # ---------- background tasks ----------

    @tasks.loop(minutes=CHECK_INTERVAL)
    async def check_new_solves(self):
        """Background task to check for new challenge solves."""
        # An uncaught exception stops a discord.py task loop for good, and the bot
        # then stays online but never announces anything again.
        try:
            for guild_id in await db.get_guild_ids():
                guild = self.get_guild(guild_id)
                if not guild:
                    print(f"[SKIP] Guild {guild_id} not found (bot may have been removed)")
                    continue
                async with self.check_lock:
                    await self.check_guild(guild_id)
                    channel = await self._get_announcement_channel(guild)
                    await self.announce_new_solves(guild, channel)
                    await self.update_live_leaderboards(guild)
        except Exception:
            print("[loop] check_new_solves failed:")
            traceback.print_exc()

    @check_new_solves.before_loop
    async def _before_check(self):
        await self.wait_until_ready()

    @tasks.loop(hours=24)
    async def daily_backup(self):
        """Keep one SQLite copy per day in backups/, the last BACKUPS_KEPT days."""
        try:
            BACKUP_DIR.mkdir(exist_ok=True)
            dest = BACKUP_DIR / f"cryptohack_bot-{date.today().isoformat()}.db"
            await db.backup_db(dest)
            for old in sorted(BACKUP_DIR.glob("cryptohack_bot-*.db"))[:-BACKUPS_KEPT]:
                old.unlink()
            print(f"[backup] wrote {dest.name}")
        except Exception:
            print("[backup] failed:")
            traceback.print_exc()

    # ---------- CryptoHack data ----------

    async def fetch_and_cache(self, username: str) -> CryptoHackUser:
        user = await fetch_user(username, self.session)
        key = username.lower()
        self.ch_users[key] = user
        self.fetched_at[key] = time.monotonic()
        for challenge in user.solved_challenges:
            self.challenge_solves[challenge.name] = challenge.solves
        return user

    async def get_ch_user(self, username: str) -> CryptoHackUser:
        """Cached user if fetched during the last two check intervals, else a fresh fetch."""
        key = username.lower()
        if key in self.ch_users and time.monotonic() - self.fetched_at[key] < CHECK_INTERVAL * 120:
            return self.ch_users[key]
        return await self.fetch_and_cache(username)

    async def refresh_category_totals(self):
        if time.monotonic() - self.category_totals_at < CATEGORY_TOTALS_TTL and self.category_totals:
            return
        totals = await fetch_category_totals(self.session)
        if totals:
            self.category_totals = totals
            self.category_totals_at = time.monotonic()
        else:
            print("[categories] could not read category totals, completion announcements paused")

    # ---------- detection ----------

    async def check_guild(self, guild_id: int):
        """Fetch every tracked user of a guild and store their new solves."""
        await self.refresh_category_totals()
        for user_data in await db.get_tracked_users(guild_id):
            try:
                await self._check_user_solves(guild_id, user_data["username"])
            except Exception as e:
                print(f"Error checking solves for {user_data['username']}: {e}")
            # Rate limiting - wait a bit between API calls
            await asyncio.sleep(1)

    async def _check_user_solves(self, guild_id: int, username: str):
        """Check for new solves by a specific user."""
        try:
            user = await self.fetch_and_cache(username)
        except CryptoHackAPIError as e:
            print(f"[api] {username}: {e}")
            return

        existing_solves = await db.get_solved_challenges(guild_id, username)

        # The API lists newest first; insert oldest first so ids follow solve order.
        for challenge in reversed(user.solved_challenges):
            if challenge.name not in existing_solves:
                is_first_blood = await db.check_and_set_first_blood(
                    guild_id, challenge.name, username
                )
                await db.add_solved_challenge(
                    guild_id=guild_id,
                    username=username,
                    challenge_name=challenge.name,
                    category=challenge.category,
                    points=challenge.points,
                    solved_date=challenge.date,
                    first_blood=is_first_blood
                )

        await self.update_progress(guild_id, user)

    async def update_progress(self, guild_id: int, user: CryptoHackUser, announce: bool = True):
        """Compare level / rank tier / completed categories with the stored ones and queue milestones."""
        tier = rank_tier(user.rank)
        completed = None
        if self.category_totals:
            counts = Counter(c.category for c in user.solved_challenges)
            completed = {cat for cat, total in self.category_totals.items() if total and counts[cat] >= total}

        prev = await db.get_progress(guild_id, user.username)
        if prev is None or not announce:
            await db.save_progress(guild_id, user.username, user.level, tier, completed)
            return

        events = []
        if user.level > (prev["level"] or 0):
            events.append(("level", user.level))
        best_tier = prev["best_rank_tier"]
        if tier is not None and (best_tier is None or tier < best_tier):
            events.append(("rank", tier))
            best_tier = tier
        if completed is None:
            completed = prev["completed"]
        elif prev["completed"] is None:
            pass  # totals were unknown until now: seed silently rather than announce old completions
        else:
            for cat in sorted(completed - prev["completed"]):
                events.append(("category", cat))
            completed |= prev["completed"]

        await db.save_progress(guild_id, user.username, max(user.level, prev["level"] or 0), best_tier, completed)
        for kind, value in events:
            self.pending_events[guild_id].append({"kind": kind, "value": value, "user": user})

    # ---------- leaderboard ----------

    async def leaderboard_embed(self, guild: discord.Guild) -> discord.Embed:
        """Leaderboard of the guild from cached data (fresh after each check)."""
        users_data = []
        for user_info in await db.get_tracked_users(guild.id):
            try:
                user = await self.get_ch_user(user_info["username"])
            except CryptoHackAPIError:
                continue
            users_data.append((
                user.username, user.score, user.rank, user.level,
                len(user.solved_challenges), user_info["discord_user_id"],
            ))
        users_data.sort(key=lambda x: x[1], reverse=True)
        embed = create_leaderboard_embed(users_data, guild.name)
        embed.timestamp = discord.utils.utcnow()
        embed.set_footer(text=f"CryptoHack · mis à jour toutes les {CHECK_INTERVAL} min", icon_url=FOOTER_ICON)
        return embed

    async def update_live_leaderboards(self, guild: discord.Guild):
        """Edit the live /leaderboard message of each channel; forget the ones that are gone."""
        live = await db.get_live_leaderboards(guild.id)
        if not live:
            return
        embed = await self.leaderboard_embed(guild)
        for channel_id, message_id in live:
            try:
                channel = guild.get_channel_or_thread(channel_id) or await self.fetch_channel(channel_id)
                await channel.get_partial_message(message_id).edit(embed=embed, allowed_mentions=NO_PINGS)
            except (discord.NotFound, discord.Forbidden) as e:
                # Message deleted, or channel no longer reachable: stop updating it.
                print(f"[leaderboard] stop updating {message_id} in {channel_id}: {e}")
                await db.delete_live_leaderboard(guild.id, channel_id)
            except discord.HTTPException as e:
                print(f"[leaderboard] update of {message_id} failed, retrying next cycle: {e}")

    # ---------- announcements ----------

    async def _get_announcement_channel(self, guild: discord.Guild):
        """Configured channel, else #cryptohack, else the system channel."""
        channel_id = await db.get_announcement_channel(guild.id)
        if channel_id:
            channel = guild.get_channel(channel_id)
            if channel is None:
                try:
                    channel = await self.fetch_channel(channel_id)
                except Exception as e:
                    print(f"[announce] channel {channel_id} unreachable in {guild.name}: {e}")
            if channel is not None:
                return channel
        return discord.utils.get(guild.text_channels, name="cryptohack") or guild.system_channel

    async def avatar_url(self, guild: discord.Guild, discord_user_id: Optional[int]) -> Optional[str]:
        """Server avatar of a linked member (or their global avatar), as a PNG URL."""
        if not discord_user_id:
            return None
        try:
            member = guild.get_member(discord_user_id) or await guild.fetch_member(discord_user_id)
        except discord.HTTPException:
            try:
                member = await self.fetch_user(discord_user_id)
            except discord.HTTPException:
                return None
        return member.display_avatar.replace(format="png", size=128).url

    async def _render_solve(self, guild: discord.Guild, solve: dict, discord_user_id: Optional[int]) -> dict:
        """Build the message for one solve: the image, or an embed if rendering fails."""
        username = solve["cryptohack_username"]
        mention = f"<@{discord_user_id}>" if discord_user_id else None
        try:
            try:
                score = (await self.get_ch_user(username)).score
            except CryptoHackAPIError:
                score = "?"

            solvers = await db.get_challenge_solvers(guild.id, solve["challenge_name"])
            server_rank = next(
                (i + 1 for i, s in enumerate(solvers) if s["cryptohack_username"] == username),
                len(solvers),
            )

            image_bytes = await generate_solve_image(
                username=username,
                score=score,
                challenge_name=solve["challenge_name"],
                category=solve["challenge_category"],
                points=solve["challenge_points"],
                server_rank=server_rank,
                total_solvers=self.challenge_solves.get(solve["challenge_name"], 0),
                is_first_blood=solve["first_blood"],
                avatar_url=await self.avatar_url(guild, discord_user_id),
                session=self.session
            )
            return {"content": mention, "file": discord.File(image_bytes, filename="solve.png")}
        except Exception:
            print(f"[image] rendering failed for {username} / {solve['challenge_name']}, sending embed:")
            traceback.print_exc()
            return {"content": mention, "embed": create_solve_embed(solve, self.challenge_solves.get(solve["challenge_name"]))}

    async def announce_new_solves(self, guild: discord.Guild, channel) -> int:
        """Post every unannounced solve of the guild in `channel`, then queued milestones. Returns solves posted."""
        unannounced = await db.get_unannounced_solves(guild.id)
        if channel is None:
            if unannounced:
                print(f"[announce] no channel available in {guild.name}, dropping {len(unannounced)} solve(s)")
            for solve in unannounced:
                await db.mark_challenge_announced(guild.id, solve["cryptohack_username"], solve["challenge_name"])
            self.pending_events.pop(guild.id, None)
            return 0

        links = {u["username"]: u["discord_user_id"] for u in await db.get_tracked_users(guild.id)}
        posted = 0
        for solve in unannounced:
            key = (guild.id, solve["cryptohack_username"], solve["challenge_name"])
            discord_user_id = links.get(solve["cryptohack_username"])
            try:
                await channel.send(allowed_mentions=NO_PINGS, **await self._render_solve(guild, solve, discord_user_id))
                posted += 1
            except discord.Forbidden:
                # Usually "Attach Files" missing in that channel: fall back to an embed.
                try:
                    await channel.send(embed=create_solve_embed(solve, self.challenge_solves.get(solve["challenge_name"])))
                    posted += 1
                    print(f"[announce] cannot attach files in #{channel} ({guild.name}), sent embed instead")
                except discord.Forbidden:
                    print(f"[announce] no permission to post in #{channel} ({guild.name}), dropping {key[1:]}")
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as e:
                # Transient (Discord 5xx, network): keep it unannounced and retry next cycle.
                self.send_failures[key] += 1
                if self.send_failures[key] < MAX_SEND_ATTEMPTS:
                    print(f"[announce] send failed for {key[1:]} ({e}), retrying next cycle")
                    return posted
                print(f"[announce] giving up on {key[1:]} after {MAX_SEND_ATTEMPTS} attempts: {e}")
            self.send_failures.pop(key, None)
            await db.mark_challenge_announced(*key)

        for event in self.pending_events.pop(guild.id, []):
            discord_user_id = links.get(event["user"].username.lower())
            try:
                await channel.send(allowed_mentions=NO_PINGS, **milestone_message(event, discord_user_id, self.category_totals))
            except discord.HTTPException as e:
                print(f"[announce] milestone {event['kind']} for {event['user'].username} not sent: {e}")
        return posted


bot = CryptoHackBot()


# ============= Embed Creators =============

def who(username: str, discord_user_id: Optional[int]) -> str:
    """'**name**', followed by the linked Discord mention when there is one."""
    return f"**{username}** (<@{discord_user_id}>)" if discord_user_id else f"**{username}**"


def create_solve_embed(solve: dict, global_solves: Optional[int] = None) -> discord.Embed:
    """Create an embed for a new solve announcement (fallback when the image cannot be sent)."""
    username = solve["cryptohack_username"]
    challenge = solve["challenge_name"]
    category = solve["challenge_category"]
    points = solve["challenge_points"]
    is_first_blood = solve["first_blood"]

    if is_first_blood:
        title = "🩸 First Blood!"
        color = discord.Color.red()
        description = f"**{username}** is the first in the server to solve **{challenge}**!"
    else:
        title = "🎉 Challenge Solved!"
        color = discord.Color.green()
        description = f"**{username}** solved **{challenge}**!"

    embed = discord.Embed(title=title, description=description, color=color)
    embed.add_field(name="Category", value=category, inline=True)
    embed.add_field(name="Points", value=str(points), inline=True)
    if global_solves:
        embed.add_field(name="Solves", value=f"{global_solves:,}".replace(",", " "), inline=True)
    embed.set_footer(text="CryptoHack", icon_url=FOOTER_ICON)

    return embed


def milestone_message(event: dict, discord_user_id: Optional[int], category_totals: dict[str, int]) -> dict:
    """Message kwargs for a level up, a new rank tier or a completed category."""
    user = event["user"]
    name = who(user.username, discord_user_id)
    kind, value = event["kind"], event["value"]
    if kind == "level":
        embed = discord.Embed(title="⬆️ Level up", description=f"{name} passe au **niveau {value}**", color=discord.Color.blue())
    elif kind == "rank":
        embed = discord.Embed(title="🏆 Classement mondial",
                              description=f"{name} entre dans le **top {value}** mondial (#{user.rank})",
                              color=discord.Color.gold())
    else:
        total = category_totals.get(value, "?")
        embed = discord.Embed(title="✅ Catégorie terminée",
                              description=f"{name} a terminé **{value}** ({total}/{total})",
                              color=discord.Color.green())
        icon = category_icon_path(value)
        embed.set_thumbnail(url="attachment://category.png")
        embed.set_footer(text="CryptoHack", icon_url=FOOTER_ICON)
        return {"embed": embed, "file": discord.File(icon, filename="category.png")}
    embed.set_footer(text="CryptoHack", icon_url=FOOTER_ICON)
    return {"embed": embed}


def create_user_embed(user, discord_user_id: Optional[int] = None) -> discord.Embed:
    """Create an embed for user profile display."""
    embed = discord.Embed(
        title=f"🔐 {user.username}",
        url=user.profile_url,
        color=discord.Color.blue()
    )

    description = []
    if user.country:
        description.append(f":flag_{user.country}:")
    if discord_user_id:
        description.append(f"<@{discord_user_id}>")
    if description:
        embed.description = " ".join(description)

    embed.add_field(name="🏆 Score", value=str(user.score), inline=True)
    embed.add_field(name="📊 Rank", value=f"#{user.rank}", inline=True)
    embed.add_field(name="⭐ Level", value=str(user.level), inline=True)
    embed.add_field(name="🩸 First Bloods", value=str(user.first_bloods), inline=True)
    embed.add_field(name="✅ Challenges Solved", value=str(len(user.solved_challenges)), inline=True)
    embed.add_field(name="📅 Joined", value=user.joined, inline=True)

    embed.set_footer(text="CryptoHack", icon_url=FOOTER_ICON)

    return embed


def create_leaderboard_embed(users_data: list[tuple], guild_name: str) -> discord.Embed:
    """Create a leaderboard embed."""
    embed = discord.Embed(
        title=f"🏆 {guild_name} CryptoHack Leaderboard",
        color=discord.Color.gold()
    )

    if not users_data:
        embed.description = "No tracked users yet. Use `/adduser` to add users!"
        return embed

    leaderboard_text = ""
    medals = ["🥇", "🥈", "🥉"]

    for i, (username, score, rank, level, solved_count, discord_user_id) in enumerate(users_data):
        medal = medals[i] if i < 3 else f"**{i + 1}.**"
        rank_text = f"#{rank}" if rank else "unranked"
        leaderboard_text += f"{medal} {who(username, discord_user_id)} - {score} pts ({rank_text}, Lvl {level}, {solved_count} solved)\n"

    embed.description = leaderboard_text
    embed.set_footer(text="CryptoHack", icon_url=FOOTER_ICON)

    return embed


def create_challenge_embed(challenge_name: str, solvers: list[dict], category: str = None, points: int = None,
                           global_solves: Optional[int] = None) -> discord.Embed:
    """Create an embed showing who solved a challenge."""
    embed = discord.Embed(
        title=f"📝 {challenge_name}",
        color=discord.Color.purple()
    )

    if category:
        embed.add_field(name="Category", value=category, inline=True)
    if points:
        embed.add_field(name="Points", value=str(points), inline=True)
    if global_solves:
        embed.add_field(name="Worldwide", value=format_solvers(global_solves), inline=True)

    if not solvers:
        embed.description = "No one from this server has solved this challenge yet."
    else:
        solver_text = ""
        for i, solver in enumerate(solvers):
            badge = " 🩸" if solver.get("first_blood") else ""
            solver_text += f"**{i + 1}.** {who(solver['cryptohack_username'], solver.get('discord_user_id'))}{badge} - {solver['solved_date']}\n"

        embed.add_field(name=f"Solvers ({len(solvers)})", value=solver_text[:1024], inline=False)

    embed.set_footer(text="CryptoHack", icon_url=FOOTER_ICON)

    return embed


# ============= Slash Commands =============

async def tracked_autocomplete(interaction: discord.Interaction, current: str) -> list[app_commands.Choice[str]]:
    """Suggest the CryptoHack users tracked in this server."""
    current = current.lower()
    names = [u["username"] for u in await db.get_tracked_users(interaction.guild_id) if current in u["username"]]
    return [app_commands.Choice(name=n, value=n) for n in sorted(names)[:25]]


@bot.tree.command(name="adduser", description="Add a CryptoHack user to track")
@app_commands.describe(
    username="The CryptoHack username to track",
    member="Discord member to link: their avatar goes on the images and they get mentioned",
)
async def add_user(interaction: discord.Interaction, username: str, member: Optional[discord.Member] = None):
    """Add a CryptoHack user to the tracking list."""
    await interaction.response.defer()

    # Verify user exists on CryptoHack
    try:
        user = await bot.fetch_and_cache(username)
    except UserNotFoundError:
        await interaction.followup.send(f"❌ User `{username}` not found on CryptoHack.", ephemeral=True)
        return
    except CryptoHackAPIError as e:
        await interaction.followup.send(f"❌ Error connecting to CryptoHack: {e}", ephemeral=True)
        return

    member_id = member.id if member else None

    # Under the lock, or the background loop could see the new user before its
    # history is stored and announce every past solve.
    async with bot.check_lock:
        added = await db.add_user(interaction.guild_id, user.username, member_id)
        if added:
            await bot.refresh_category_totals()
            # Store existing solves as already announced, oldest first
            for challenge in reversed(user.solved_challenges):
                is_first = await db.check_and_set_first_blood(
                    interaction.guild_id, challenge.name, user.username
                )
                await db.add_solved_challenge(
                    guild_id=interaction.guild_id,
                    username=user.username,
                    challenge_name=challenge.name,
                    category=challenge.category,
                    points=challenge.points,
                    solved_date=challenge.date,
                    first_blood=is_first
                )
                await db.mark_challenge_announced(
                    interaction.guild_id, user.username, challenge.name
                )
            await bot.update_progress(interaction.guild_id, user, announce=False)
        elif member_id:
            await db.link_user(interaction.guild_id, user.username, member_id)

    if added:
        await interaction.followup.send(
            f"✅ Now tracking **{user.username}**!",
            embed=create_user_embed(user, member_id),
            allowed_mentions=NO_PINGS,
        )
    elif member_id:
        await interaction.followup.send(
            f"🔗 `{user.username}` was already tracked, now linked to {member.mention}.",
            allowed_mentions=NO_PINGS,
        )
    else:
        await interaction.followup.send(f"ℹ️ User `{user.username}` is already being tracked.", ephemeral=True)
    await bot.update_live_leaderboards(interaction.guild)


@bot.tree.command(name="link", description="Link a tracked CryptoHack user to a Discord member")
@app_commands.autocomplete(username=tracked_autocomplete)
@app_commands.describe(
    username="A tracked CryptoHack username",
    member="Discord member to link (defaults to you)",
)
async def link(interaction: discord.Interaction, username: str, member: Optional[discord.Member] = None):
    member = member or interaction.user
    if await db.link_user(interaction.guild_id, username, member.id):
        await interaction.response.send_message(
            f"🔗 `{username}` is now linked to {member.mention}.", allowed_mentions=NO_PINGS
        )
        await bot.update_live_leaderboards(interaction.guild)
    else:
        await interaction.response.send_message(
            f"❌ `{username}` is not tracked here. Use `/adduser` first.", ephemeral=True
        )


@bot.tree.command(name="unlink", description="Remove the Discord link of a tracked CryptoHack user")
@app_commands.autocomplete(username=tracked_autocomplete)
@app_commands.describe(username="A tracked CryptoHack username")
async def unlink(interaction: discord.Interaction, username: str):
    if await db.link_user(interaction.guild_id, username, None):
        await interaction.response.send_message(f"✅ `{username}` is no longer linked.")
        await bot.update_live_leaderboards(interaction.guild)
    else:
        await interaction.response.send_message(f"❌ `{username}` is not tracked here.", ephemeral=True)


@bot.tree.command(name="removeuser", description="Remove a CryptoHack user from tracking")
@app_commands.autocomplete(username=tracked_autocomplete)
@app_commands.describe(username="The CryptoHack username to stop tracking")
async def remove_user(interaction: discord.Interaction, username: str):
    """Remove a user from the tracking list."""
    removed = await db.remove_user(interaction.guild_id, username)

    if removed:
        await interaction.response.send_message(f"✅ Stopped tracking `{username}`.")
        await bot.update_live_leaderboards(interaction.guild)
    else:
        await interaction.response.send_message(
            f"❌ User `{username}` is not being tracked.",
            ephemeral=True
        )


@bot.tree.command(name="users", description="List all tracked CryptoHack users")
async def list_users(interaction: discord.Interaction):
    """List all tracked users in the server."""
    await interaction.response.defer()

    tracked = await db.get_tracked_users(interaction.guild_id)

    if not tracked:
        await interaction.followup.send("No users are being tracked. Use `/adduser` to add someone!")
        return

    embed = discord.Embed(
        title="📋 Tracked CryptoHack Users",
        color=discord.Color.blue()
    )
    embed.description = "\n".join(f"• {who(u['username'], u['discord_user_id'])}" for u in tracked)
    embed.set_footer(text=f"{len(tracked)} users tracked")

    await interaction.followup.send(embed=embed)


@bot.tree.command(name="leaderboard", description="Post the server's CryptoHack leaderboard, kept up to date automatically")
async def leaderboard(interaction: discord.Interaction):
    """Display the server leaderboard; the latest one of each channel updates itself."""
    await interaction.response.defer()

    tracked = await db.get_tracked_users(interaction.guild_id)

    if not tracked:
        await interaction.followup.send("No users are being tracked. Use `/adduser` to add someone!")
        return

    message = await interaction.followup.send(
        embed=await bot.leaderboard_embed(interaction.guild), wait=True, allowed_mentions=NO_PINGS
    )
    # This message becomes the channel's live leaderboard, edited after every check.
    await db.set_live_leaderboard(interaction.guild_id, interaction.channel_id, message.id)


@bot.tree.command(name="profile", description="Show a CryptoHack user's profile")
@app_commands.autocomplete(username=tracked_autocomplete)
@app_commands.describe(username="The CryptoHack username to look up")
async def profile(interaction: discord.Interaction, username: str):
    """Display a user's CryptoHack profile."""
    await interaction.response.defer()

    try:
        user = await bot.fetch_and_cache(username)
    except UserNotFoundError:
        await interaction.followup.send(f"❌ User `{username}` not found on CryptoHack.", ephemeral=True)
        return
    except CryptoHackAPIError as e:
        await interaction.followup.send(f"❌ Error: {e}", ephemeral=True)
        return

    discord_user_id = await db.get_discord_user_id(interaction.guild_id, user.username)
    await interaction.followup.send(embed=create_user_embed(user, discord_user_id))


@bot.tree.command(name="challenge", description="See who solved a specific challenge")
@app_commands.describe(challenge_name="The name of the challenge")
async def challenge(interaction: discord.Interaction, challenge_name: str):
    """Show who in the server solved a specific challenge."""
    await interaction.response.defer()

    info = await db.get_challenge_info(interaction.guild_id, challenge_name)
    category = points = None
    if info:
        challenge_name, category, points = info
    solvers = await db.get_challenge_solvers(interaction.guild_id, challenge_name)

    embed = create_challenge_embed(challenge_name, solvers, category, points, bot.challenge_solves.get(challenge_name))
    await interaction.followup.send(embed=embed)


@challenge.autocomplete("challenge_name")
async def challenge_autocomplete(interaction: discord.Interaction, current: str):
    names = await db.search_challenges(interaction.guild_id, current)
    return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names]


@bot.tree.command(name="setchannel", description="Set the channel for solve announcements")
@app_commands.describe(channel="The channel for announcements")
@app_commands.default_permissions(manage_channels=True)
async def set_channel(interaction: discord.Interaction, channel: discord.TextChannel):
    """Set the announcement channel."""
    await db.set_announcement_channel(interaction.guild_id, channel.id)
    await interaction.response.send_message(
        f"✅ Solve announcements will now be posted in {channel.mention}"
    )


@bot.tree.command(name="test", description="Preview a solve image (admins)")
@app_commands.default_permissions(manage_guild=True)
async def test_image(interaction: discord.Interaction):
    """Render a fake solve for the first tracked user of the server."""
    await interaction.response.defer(ephemeral=True)

    tracked = await db.get_tracked_users(interaction.guild_id)
    if not tracked:
        await interaction.followup.send("Add a user with `/adduser` first.", ephemeral=True)
        return
    target = tracked[0]

    try:
        user = await bot.get_ch_user(target["username"])
        image_bytes = await generate_solve_image(
            username=user.username,
            score=user.score,
            challenge_name="Test Challenge",
            category="Introduction",
            points=10,
            server_rank=1,
            total_solvers=870,
            is_first_blood=True,
            avatar_url=await bot.avatar_url(interaction.guild, target["discord_user_id"]),
            session=bot.session
        )
        file = discord.File(image_bytes, filename="test_solve.png")
        await interaction.followup.send("Test image:", file=file, ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Error: {e}", ephemeral=True)


@bot.tree.command(name="refresh", description="Manually check for new solves")
@app_commands.default_permissions(manage_guild=True)
async def refresh(interaction: discord.Interaction):
    """Manually trigger a check for new solves and post images here."""
    await interaction.response.defer()

    if not await db.get_tracked_users(interaction.guild_id):
        await interaction.followup.send("No users are being tracked.")
        return

    async with bot.check_lock:
        await bot.check_guild(interaction.guild_id)
        await bot.update_live_leaderboards(interaction.guild)
        pending = await db.get_unannounced_solves(interaction.guild_id)
        if not pending and not bot.pending_events.get(interaction.guild_id):
            await interaction.followup.send("No new solves found.")
            return
        await interaction.followup.send(f"Found {len(pending)} new solve(s):" if pending else "New milestones:")
        await bot.announce_new_solves(interaction.guild, interaction.channel)


# ============= Run Bot =============

def main():
    if not DISCORD_TOKEN:
        print("Error: DISCORD_TOKEN not set in .env file")
        print("Please copy .env.example to .env and add your bot token")
        return

    bot.run(DISCORD_TOKEN)


if __name__ == "__main__":
    main()
