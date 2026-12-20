import asyncio
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import discord

from bot import TTSBot
from playback import Playback, Speech, language_for
from settings import PersonalSettings, ServerSettings, Settings


class LanguageTests(unittest.TestCase):
    def test_detects_the_full_message(self):
        self.assertEqual(language_for("This is a complete sentence written in English.", "vi"), "en")
        self.assertEqual(language_for("Xin chào, đây là phần kiểm tra giọng nói tiếng Việt.", "en"), "vi")

    def test_falls_back_for_short_or_unsupported_text(self):
        self.assertEqual(language_for("OK 👍", "vi"), "vi")
        self.assertEqual(language_for("Cette phrase est entièrement écrite en français.", "en"), "en")


class SettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_existing_server_keeps_limits_and_can_toggle_say_access(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.sqlite3"
            db = sqlite3.connect(path)
            db.executescript("""
                CREATE TABLE server (guild_id INTEGER PRIMARY KEY, cooldown INTEGER, max_length INTEGER);
                INSERT INTO server VALUES (1, 8, 120);
            """)
            db.close()
            async with Settings(path) as settings:
                self.assertEqual(await settings.server(1), ServerSettings(8, 120, "everyone"))
                await settings.server(1, say_access="allowlist")
            async with Settings(path) as settings:
                self.assertEqual(await settings.server(1), ServerSettings(8, 120, "allowlist"))
                await settings.server(1, say_access="everyone")
                self.assertEqual(await settings.server(1), ServerSettings(8, 120, "everyone"))

    async def test_defaults_partial_updates_and_persistence(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "settings.sqlite3"
            async with Settings(path) as settings:
                self.assertEqual(await settings.personal(1, 2), PersonalSettings())
                self.assertEqual(await settings.server(1), ServerSettings())
                await asyncio.gather(
                    settings.personal(1, 2, language="vi"),
                    settings.personal(1, 2, speed=20),
                    settings.server(1, max_length=100),
                )
            async with Settings(path) as settings:
                self.assertEqual(await settings.personal(1, 2), PersonalSettings(language="vi", speed=20))
                self.assertEqual(await settings.personal(2, 2), PersonalSettings())
                self.assertEqual(await settings.server(1), ServerSettings(max_length=100))

    async def test_allowlists_are_scoped_to_each_server(self):
        async with Settings(Path(":memory:")) as settings:
            await settings.set_allowed(1, "channel", 2, True)
            await settings.set_allowed(2, "user", 3, True)
            self.assertFalse(await settings.allowed(1, "user", 3))
            await settings.set_allowed(1, "user", 3, True)
            self.assertTrue(await settings.allowed(1, "user", 3))
            self.assertEqual(await settings.allowlist(1, "user", 0), [3])
            await settings.set_allowed(1, "channel", 2, False)
            self.assertFalse(await settings.allowed(1, "channel", 2))


class FakeVoice:
    def __init__(self):
        self.channel = SimpleNamespace(id=10)
        self.started = asyncio.Queue()
        self.after = None

    def is_connected(self):
        return True

    def play(self, source, *, after):
        if self.after is not None:
            raise AssertionError("Playback overlapped")
        self.after = after
        self.started.put_nowait(source.read())

    def stop(self):
        after, self.after = self.after, None
        if after:
            after(None)


class PlaybackTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.player = Playback("ffmpeg")
        self.player.voice = FakeVoice()
        self.player.channel_id = 10
        self.channel = SimpleNamespace(send=AsyncMock())
        self.addAsyncCleanup(self.player.stop)

    def enqueue(self, text):
        self.player.enqueue(Speech(text, PersonalSettings(), self.channel))

    async def audio(self):
        return await asyncio.wait_for(self.player.voice.started.get(), timeout=1)

    async def test_fifo_and_failed_synthesis(self):
        with patch("playback.synthesize", side_effect=[b"a" * 3840, RuntimeError(), b"c" * 3840]):
            self.enqueue("first")
            self.enqueue("second")
            self.enqueue("third")
            self.assertEqual(await self.audio(), b"a" * 3840)
            self.assertEqual(len(self.player.pending), 2)
            self.player.voice.stop()
            self.assertEqual(await self.audio(), b"c" * 3840)
            self.channel.send.assert_awaited_once()
            self.player.voice.stop()
            await asyncio.wait_for(self.player.worker, timeout=1)

    async def test_clear_preserves_current_and_stop_cancels_it(self):
        with patch("playback.synthesize", return_value=b"a" * 3840) as synthesize:
            self.enqueue("first")
            self.enqueue("second")
            await self.audio()
            self.player.pending.clear()
            self.assertTrue(self.player.current)
            self.assertIsNotNone(self.player.voice.after)
            self.enqueue("third")
            await self.player.stop()
            synthesize.assert_awaited_once()
            self.assertFalse(self.player.pending)
            self.assertFalse(self.player.connected())
            self.assertFalse(self.player.current)
            self.assertIsNone(self.player.voice)

    async def test_stop_during_synthesis_prevents_playback(self):
        started = asyncio.Event()

        async def slow_synthesis(*args):
            started.set()
            await asyncio.Future()

        with patch("playback.synthesize", side_effect=slow_synthesis):
            self.enqueue("first")
            await asyncio.wait_for(started.wait(), timeout=1)
            voice = self.player.voice
            await self.player.stop()
            self.assertTrue(voice.started.empty())


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def test_join_enables_speech_and_disconnect_clears_playback(self):
        async with Settings(Path(":memory:")) as settings, TTSBot(settings, "ffmpeg", None) as bot:
            with patch.object(bot.tree, "sync", new_callable=AsyncMock):
                await bot.setup_hook()
            join = bot.tree.get_command("join")
            leave = bot.tree.get_command("leave")
            channel = Mock(spec=discord.VoiceChannel, id=10)
            guild = SimpleNamespace(id=1, voice_client=None)
            interaction = SimpleNamespace(
                guild=guild, guild_id=1, user=SimpleNamespace(voice=SimpleNamespace(channel=channel)),
                response=SimpleNamespace(defer=AsyncMock()), followup=SimpleNamespace(send=AsyncMock()),
            )
            player = bot.player(1)
            for forced in (True, False):
                voice = FakeVoice()
                voice.disconnect = AsyncMock()
                channel.connect = AsyncMock(return_value=voice)
                await join.callback(join.binding, interaction)
                self.assertTrue(player.connected())
                guild.voice_client = voice
                with patch("playback.synthesize", return_value=b"a" * 3840):
                    speech = Speech("hello", PersonalSettings(), AsyncMock())
                    player.enqueue(speech)
                    player.enqueue(speech)
                    await asyncio.wait_for(voice.started.get(), timeout=1)
                    if forced:
                        member = SimpleNamespace(id=123, guild=guild, voice=None)
                        guild.voice_client = None
                        with patch.object(bot._connection, "user", member):
                            await bot.on_voice_state_update(
                                member, SimpleNamespace(channel=channel), SimpleNamespace(channel=None)
                            )
                    else:
                        await leave.callback(leave.binding, interaction)
                        voice.disconnect.assert_awaited_once_with(force=True)
                self.assertIsNone(voice.after)
                self.assertIsNone(player.worker)
                self.assertIsNone(player.voice)
                self.assertIsNone(player.channel_id)
                self.assertFalse(player.pending)

    async def test_slash_commands_register_on_the_test_server(self):
        async with Settings(Path(":memory:")) as settings, TTSBot(settings, "ffmpeg", 123) as bot:
            with patch.object(bot.tree, "sync", new_callable=AsyncMock) as sync:
                await bot.setup_hook()
            guild = sync.await_args.kwargs["guild"]
            self.assertEqual(guild.id, 123)
            self.assertEqual(
                {command.name for command in bot.tree.get_commands(guild=guild)},
                {"say", "join", "leave", "pause", "resume", "queue",
                 "clear-queue", "config"},
            )
            queue = bot.tree.get_command("queue", guild=guild)
            self.assertTrue(queue.default_permissions.administrator)
            with self.assertRaises(discord.app_commands.MissingPermissions):
                await queue._check_can_run(SimpleNamespace(permissions=discord.Permissions.none()))
            config = bot.tree.get_command("config", guild=guild)
            self.assertEqual({command.name for command in config.commands},
                             {"personal", "server", "channel", "user", "allowlist"})

    async def test_say_slash_command_checks_permissions_cooldown_and_length(self):
        async with Settings(Path(":memory:")) as settings, TTSBot(settings, "ffmpeg", None) as bot:
            with patch.object(bot.tree, "sync", new_callable=AsyncMock):
                await bot.setup_hook()
            say = bot.tree.get_command("say")
            personal = bot.tree.get_command("config").get_command("personal")
            player = bot.player(1)
            player.voice = FakeVoice()
            player.channel_id = 10
            interaction = SimpleNamespace(
                guild_id=1,
                channel_id=4,
                channel=SimpleNamespace(id=4, send=AsyncMock()),
                user=SimpleNamespace(id=2, voice=SimpleNamespace(channel=player.voice.channel)),
                response=SimpleNamespace(defer=AsyncMock()),
                followup=SimpleNamespace(send=AsyncMock()),
            )
            with patch.object(player, "enqueue") as enqueue:
                await say.callback(say.binding, interaction, text="hello")
                enqueue.assert_not_called()
                self.assertIn("text channel", interaction.followup.send.await_args.args[0])
                await settings.set_allowed(1, "channel", 4, True)
                self.assertIsNone(await say.binding.admission_error(interaction, "hello", player))
                await settings.server(1, say_access="allowlist")
                await settings.server(1, max_length=20)
                await say.callback(say.binding, interaction, text="hello")
                enqueue.assert_not_called()
                self.assertIn("user allowlist", interaction.followup.send.await_args.args[0])
                await settings.set_allowed(1, "user", 2, True)
                await say.callback(say.binding, interaction, text="x" * 21)
                enqueue.assert_not_called()
                self.assertIn("characters", interaction.followup.send.await_args.args[0])

                await personal.callback(personal.binding, interaction, language="vi", pitch=10)
                await say.callback(say.binding, interaction, text=" hello ")
                self.assertIn("Microsoft", interaction.followup.send.await_args.args[0])
                await say.callback(say.binding, interaction, text="hello again")
                self.assertIn("Wait", interaction.followup.send.await_args.args[0])
                enqueue.assert_called_once()
                speech = enqueue.call_args.args[0]
                self.assertEqual(speech.text, "hello")
                self.assertEqual(speech.preferences, PersonalSettings(language="vi", pitch=10))
