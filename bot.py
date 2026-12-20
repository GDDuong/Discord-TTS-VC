import argparse
import asyncio
import logging
import math
import os
import shutil
from pathlib import Path
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv

from playback import Playback, Speech
from settings import Settings

log = logging.getLogger(__name__)
DISCLOSURE = "Text submitted with `/say` is sent to Microsoft's online TTS service."
NO_MENTIONS = discord.AllowedMentions.none()


class TTSBot(commands.Bot):
    def __init__(self, settings: Settings, ffmpeg: str, test_guild: int | None):
        super().__init__(command_prefix=(), help_command=None, intents=discord.Intents.default(),
                         allowed_mentions=NO_MENTIONS)
        self.settings = settings
        self.ffmpeg = ffmpeg
        self.test_guild = test_guild
        self.players: dict[int, Playback] = {}

    def player(self, guild_id: int) -> Playback:
        if guild_id not in self.players:
            self.players[guild_id] = Playback(self.ffmpeg)
        return self.players[guild_id]

    async def setup_hook(self):
        await self.add_cog(Controls(self))
        log.debug("Syncing slash commands for %s", self.test_guild or "all servers")
        if self.test_guild:
            guild = discord.Object(id=self.test_guild)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()

    async def on_ready(self):
        log.info("Connected to Discord as %s", self.user)

    async def on_voice_state_update(self, member, before, after):
        if member.id != self.user.id or before.channel == after.channel:
            return
        player = self.players.get(member.guild.id)
        if player is None:
            return
        async with player.lock:
            current = member.voice
            if player.channel_id and (
                current is None or current.channel is None or current.channel.id != player.channel_id
            ):
                await player.stop()
                log.info("Voice disconnected or moved in server %s. Cleared speech.", member.guild.id)

    async def on_guild_remove(self, guild: discord.Guild):
        player = self.players.pop(guild.id, None)
        if player:
            async with player.lock:
                await player.stop()

    async def close(self):
        for player in list(self.players.values()):
            async with player.lock:
                await player.stop()
        await super().close()


class Controls(commands.Cog):
    config = app_commands.Group(name="config", description="Personal and server TTS settings.",
                                guild_only=True)

    def __init__(self, bot: TTSBot):
        self.bot = bot

    @app_commands.command(description="Speak a message in the bot's voice channel.")
    @app_commands.guild_only()
    @app_commands.describe(text="The message to speak")
    async def say(self, interaction: discord.Interaction, text: str):
        await interaction.response.defer(ephemeral=True)
        text = text.strip()
        log.debug("Received /say in server %s (%d characters)", interaction.guild_id, len(text))
        player = self.bot.player(interaction.guild_id)
        async with player.lock:
            rejection = await self.admission_error(interaction, text, player)
            if rejection is None:
                prefs = await self.bot.settings.personal(interaction.guild_id, interaction.user.id)
                await asyncio.wait_for(
                    interaction.followup.send(f"Queued. {DISCLOSURE}", ephemeral=True), timeout=5
                )
                player.last_request[interaction.user.id] = asyncio.get_running_loop().time()
                player.enqueue(Speech(text, prefs, interaction.channel))
                return
        log.debug("Rejected /say in server %s: %s", interaction.guild_id, rejection)
        await interaction.followup.send(rejection, ephemeral=True)

    async def admission_error(self, interaction: discord.Interaction, text: str, player: Playback) -> str | None:
        user = interaction.user
        if not await self.bot.settings.allowed(interaction.guild_id, "channel", interaction.channel_id):
            return "This text channel must be on the TTS allowlist."
        limits = await self.bot.settings.server(interaction.guild_id)
        if limits.say_access == "allowlist" and not await self.bot.settings.allowed(
            interaction.guild_id, "user", user.id
        ):
            return "Your account must be on the TTS user allowlist."
        if not player.connected():
            return "TTS is off. Ask a server admin to use `/join`."
        if not user.voice or not user.voice.channel or user.voice.channel.id != player.channel_id:
            return "Join the bot's voice channel to use TTS."
        if not text or len(text) > limits.max_length:
            return f"Use `/say` with 1–{limits.max_length} characters."
        now = asyncio.get_running_loop().time()
        player.last_request = {
            user_id: last for user_id, last in player.last_request.items() if now - last < 60
        }
        wait = limits.cooldown - (now - player.last_request.get(user.id, float("-inf")))
        if wait > 0:
            return f"Wait {math.ceil(wait)} more second(s) before using TTS."
        if len(player.pending) >= player.MAX_PENDING:
            return "The TTS queue is full. Try again after a message plays."
        return None

    @app_commands.command(description="Join your voice channel and enable speech.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def join(self, interaction: discord.Interaction):
        member_voice = interaction.user.voice
        channel = member_voice.channel if member_voice else None
        if not isinstance(channel, discord.VoiceChannel):
            await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        player = self.bot.player(interaction.guild_id)
        async with player.lock:
            voice = interaction.guild.voice_client
            if voice and voice.is_connected():
                message = ("Already connected." if voice.channel.id == channel.id and player.connected()
                           else "Use `/leave` before changing voice channels.")
            else:
                await player.stop()
                if voice:
                    await voice.disconnect(force=True)
                player.voice = await channel.connect(timeout=15, reconnect=False, self_deaf=True)
                player.channel_id = channel.id
                log.info("Joined voice in server %s", interaction.guild_id)
                message = f"Connected. TTS is on in approved text channels. {DISCLOSURE}"
        await interaction.followup.send(message, ephemeral=True)

    @app_commands.command(description="Stop TTS and disconnect from voice.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def leave(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        player = self.bot.player(interaction.guild_id)
        async with player.lock:
            await player.stop()
            voice = interaction.guild.voice_client
            if voice:
                await voice.disconnect(force=True)
            log.info("Left voice in server %s", interaction.guild_id)
        await interaction.followup.send("TTS is off and the bot is disconnected.", ephemeral=True)

    @app_commands.command(description="Pause the current speech.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def pause(self, interaction: discord.Interaction):
        player = self.bot.player(interaction.guild_id)
        message = "There is no speech playing."
        if player.connected() and player.voice.is_playing():
            player.voice.pause()
            message = "Playback paused."
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(description="Resume paused speech.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def resume(self, interaction: discord.Interaction):
        player = self.bot.player(interaction.guild_id)
        message = "Playback is not paused."
        if player.connected() and player.voice.is_paused():
            player.voice.resume()
            message = "Playback resumed."
        await interaction.response.send_message(message, ephemeral=True)

    @app_commands.command(description="See how many TTS messages are waiting.")
    @app_commands.guild_only()
    @app_commands.default_permissions(administrator=True)
    @app_commands.checks.has_permissions(administrator=True)
    async def queue(self, interaction: discord.Interaction):
        player = self.bot.player(interaction.guild_id)
        status = "Idle"
        if not player.connected():
            status = "TTS is off"
        elif player.voice.is_paused():
            status = "Paused"
        elif player.voice.is_playing():
            status = "Playing"
        elif player.current:
            status = "Preparing speech"
        await interaction.response.send_message(
            f"{status}. {len(player.pending)} message(s) waiting.", ephemeral=True
        )

    @app_commands.command(name="clear-queue", description="Remove waiting messages from the TTS queue.")
    @app_commands.guild_only()
    @app_commands.checks.has_permissions(administrator=True)
    async def clear_queue(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        player = self.bot.player(interaction.guild_id)
        async with player.lock:
            count = len(player.pending)
            player.pending.clear()
        await interaction.followup.send(f"Removed {count} waiting message(s).", ephemeral=True)

    @config.command(description="View or update your TTS preferences on this server.")
    @app_commands.describe(language="Fallback language for short or ambiguous text",
                           voice="Voice style for either language",
                           speed="Percent adjustment", pitch="Pitch adjustment in Hz",
                           volume="Volume percent")
    async def personal(self, interaction: discord.Interaction,
                       language: Literal["en", "vi"] | None = None,
                       voice: Literal["default", "feminine", "masculine"] | None = None,
                       speed: app_commands.Range[int, -50, 100] | None = None,
                       pitch: app_commands.Range[int, -50, 50] | None = None,
                       volume: app_commands.Range[int, 0, 100] | None = None):
        await interaction.response.defer(ephemeral=True)
        prefs = await self.bot.settings.personal(interaction.guild_id, interaction.user.id,
                                                language=language, voice=voice, speed=speed,
                                                pitch=pitch, volume=volume)
        await interaction.followup.send(
            f"Preferred language **{prefs.language}** · Voice **{prefs.voice}**\n"
            f"Speed **{prefs.speed:+d}%** · Pitch **{prefs.pitch:+d} Hz** · Volume **{prefs.volume}%**\n"
            f"{DISCLOSURE}", ephemeral=True
        )

    @config.command(description="View or update TTS limits and who can use /say.")
    @app_commands.checks.has_permissions(administrator=True)
    @app_commands.describe(say_access="Who may use /say in approved text channels")
    async def server(self, interaction: discord.Interaction,
                     cooldown: app_commands.Range[int, 1, 60] | None = None,
                     max_length: app_commands.Range[int, 20, 1000] | None = None,
                     say_access: Literal["everyone", "allowlist"] | None = None):
        await interaction.response.defer(ephemeral=True)
        async with self.bot.player(interaction.guild_id).lock:
            limits = await self.bot.settings.server(interaction.guild_id, cooldown, max_length, say_access)
        await interaction.followup.send(
            f"Per-user cooldown **{limits.cooldown}s** · Message limit **{limits.max_length} characters**\n"
            f"Who can use `/say` in approved text channels: **{limits.say_access}**",
            ephemeral=True
        )

    @config.command(description="Add or remove a text channel from the TTS allowlist.")
    @app_commands.checks.has_permissions(administrator=True)
    async def channel(self, interaction: discord.Interaction, channel: discord.TextChannel, allow: bool):
        await self.update_allowlist(interaction, "channel", channel.id, allow)

    @config.command(description="Add or remove a member from the TTS allowlist.")
    @app_commands.checks.has_permissions(administrator=True)
    async def user(self, interaction: discord.Interaction, member: discord.Member, allow: bool):
        await self.update_allowlist(interaction, "user", member.id, allow)

    async def update_allowlist(self, interaction, kind, target_id, allow):
        await interaction.response.defer(ephemeral=True)
        player = self.bot.player(interaction.guild_id)
        async with player.lock:
            await self.bot.settings.set_allowed(interaction.guild_id, kind, target_id, allow)
        action = "Added to" if allow else "Removed from"
        message = f"{action} the {kind} allowlist."
        if kind == "user":
            message += " User restrictions apply when `/config server say_access:allowlist` is set."
        await interaction.followup.send(message, ephemeral=True)

    @config.command(description="List allowed text channels or users.")
    @app_commands.checks.has_permissions(administrator=True)
    async def allowlist(self, interaction: discord.Interaction, kind: Literal["channel", "user"],
                        page: app_commands.Range[int, 1, 1000000] = 1):
        await interaction.response.defer(ephemeral=True)
        ids = await self.bot.settings.allowlist(interaction.guild_id, kind, (page - 1) * 20)
        entries = [f"<#{entry}>" if kind == "channel" else f"<@{entry}>" for entry in ids[:20]]
        message = "\n".join(entries) or "No entries on this page."
        if len(ids) > 20:
            message += f"\nUse page {page + 1} to see more."
        await interaction.followup.send(message, ephemeral=True, allowed_mentions=NO_MENTIONS)

    async def cog_app_command_error(self, interaction: discord.Interaction, error: app_commands.AppCommandError):
        if isinstance(error, app_commands.MissingPermissions):
            message = "A server admin must run this command."
        else:
            original = getattr(error, "original", error)
            log.warning("Slash command failed (%s)", type(original).__name__)
            if interaction.command and interaction.command.name == "join":
                message = "Could not join voice. Check the bot's Connect and Speak permissions."
            else:
                message = "The TTS command could not be completed."
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)


async def main():
    load_dotenv(Path(__file__).with_name(".env"))
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    if not token:
        raise SystemExit("Set DISCORD_TOKEN in .env or in your environment before starting the bot.")
    ffmpeg = shutil.which(os.environ.get("FFMPEG_BINARY", "ffmpeg"))
    if not ffmpeg:
        raise SystemExit("Install FFmpeg and put it on PATH, or set FFMPEG_BINARY.")
    try:
        if opus_library := os.environ.get("OPUS_LIBRARY"):
            discord.opus.load_opus(opus_library)
        else:
            discord.opus.Encoder()
    except (OSError, discord.opus.OpusNotLoaded):
        raise SystemExit("Could not load libopus. Install it or set OPUS_LIBRARY.") from None
    database = Path(os.environ.get("TTS_DATABASE", "data/settings.sqlite3"))
    guild_id = os.environ.get("DISCORD_TEST_GUILD")
    try:
        test_guild = int(guild_id) if guild_id else None
        if test_guild is not None and test_guild <= 0:
            raise ValueError
    except ValueError:
        raise SystemExit("DISCORD_TEST_GUILD must be a positive Discord server ID.") from None
    async with Settings(database) as settings:
        async with TTSBot(settings, ffmpeg, test_guild) as bot:
            await bot.start(token)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Discord voice channel TTS bot")
    parser.add_argument("--debug", action="store_true", help="Log command, queue and voice diagnostics")
    args = parser.parse_args()
    discord.utils.setup_logging()
    if args.debug:
        log.setLevel(logging.DEBUG)
        logging.getLogger("playback").setLevel(logging.DEBUG)
        log.debug("Starting with discord.py %s", discord.__version__)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    except discord.LoginFailure:
        log.error("Discord rejected the bot token.")
        raise SystemExit(1) from None
