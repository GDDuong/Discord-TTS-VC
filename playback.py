import asyncio
import io
import logging
from collections import deque
from dataclasses import dataclass

import discord
import edge_tts
from edge_tts.exceptions import NoAudioReceived
from langdetect import DetectorFactory, detect_langs
from langdetect.lang_detect_exception import LangDetectException

from settings import PersonalSettings

log = logging.getLogger(__name__)
DetectorFactory.seed = 0
VOICES = {
    "en": {"feminine": "en-US-JennyNeural", "masculine": "en-US-GuyNeural"},
    "vi": {"feminine": "vi-VN-HoaiMyNeural", "masculine": "vi-VN-NamMinhNeural"},
}
DEFAULT_STYLE = {"en": "feminine", "vi": "masculine"}


def language_for(text: str, preferred: str) -> str:
    if sum(character.isalpha() for character in text) < 12:
        return preferred
    try:
        guesses = detect_langs(text)
    except LangDetectException:
        return preferred
    best = guesses[0]
    return best.lang if best.lang in VOICES and best.prob >= 0.80 else preferred


@dataclass(frozen=True)
class Speech:
    text: str
    preferences: PersonalSettings
    reply_channel: discord.abc.Messageable


async def synthesize(speech: Speech, ffmpeg: str) -> bytes:
    prefs = speech.preferences
    async with asyncio.timeout(30):
        language = await asyncio.to_thread(language_for, speech.text, prefs.language)
        style = DEFAULT_STYLE[language] if prefs.voice == "default" else prefs.voice
        alternate = "masculine" if style == "feminine" else "feminine"
        for candidate in (style, alternate):
            log.debug("Synthesizing with %s", VOICES[language][candidate])
            tts = edge_tts.Communicate(
                speech.text, VOICES[language][candidate], rate=f"{prefs.speed:+d}%",
                pitch=f"{prefs.pitch:+d}Hz", volume=f"{prefs.volume - 100:+d}%",
            )
            mp3 = bytearray()
            try:
                async for chunk in tts.stream():
                    if chunk["type"] == "audio":
                        mp3.extend(chunk["data"])
            except NoAudioReceived:
                if candidate == alternate or mp3:
                    raise
                log.warning("Edge TTS returned no audio for the selected %s voice", language)
            else:
                break

    process = await asyncio.create_subprocess_exec(
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        "-f", "mp3", "-i", "pipe:0", "-vn", "-f", "s16le",
        "-ar", "48000", "-ac", "2", "pipe:1",
        stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    conversion = asyncio.create_task(process.communicate(mp3))
    try:
        pcm, _ = await asyncio.wait_for(asyncio.shield(conversion), timeout=15)
    finally:
        if not conversion.done():
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await asyncio.gather(conversion, return_exceptions=True)
    if process.returncode or not pcm:
        raise RuntimeError("FFmpeg could not decode the speech")
    # Discord reads complete 20 ms frames of 48 kHz stereo 16-bit PCM.
    return pcm + bytes(-len(pcm) % 3840)


class Playback:
    MAX_PENDING = 25

    def __init__(self, ffmpeg: str):
        self.ffmpeg = ffmpeg
        self.lock = asyncio.Lock()
        self.voice: discord.VoiceClient | None = None
        self.channel_id: int | None = None
        self.pending: deque[Speech] = deque()
        self.worker: asyncio.Task | None = None
        self.current = False
        self.last_request: dict[int, float] = {}

    def connected(self) -> bool:
        return bool(self.voice and self.voice.is_connected()
                    and self.voice.channel.id == self.channel_id)

    def enqueue(self, speech: Speech):
        self.pending.append(speech)
        log.debug("Queued speech for channel %s (%d waiting)", self.channel_id, len(self.pending))
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._run())

    async def stop(self):
        log.debug("Stopping playback and discarding %d waiting messages", len(self.pending))
        self.voice = None
        self.channel_id = None
        self.pending.clear()
        if self.worker and not self.worker.done():
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        self.worker = None

    async def _run(self):
        while self.pending and self.connected():
            speech = self.pending.popleft()
            self.current = True
            try:
                pcm = await synthesize(speech, self.ffmpeg)
                if self.connected():
                    log.debug("Playing %.2f seconds in channel %s", len(pcm) / 192000, self.channel_id)
                    await self._play(pcm)
                    log.debug("Finished playback in channel %s", self.channel_id)
            except Exception as error:
                log.warning("Speech failed (%s)", type(error).__name__)
                try:
                    await asyncio.wait_for(
                        speech.reply_channel.send("A queued TTS message could not be played."),
                        timeout=5,
                    )
                except (discord.HTTPException, TimeoutError):
                    pass
            finally:
                self.current = False
        if not self.connected():
            self.pending.clear()

    async def _play(self, pcm: bytes):
        voice = self.voice
        loop = asyncio.get_running_loop()
        finished = loop.create_future()

        def finish(error):
            def resolve():
                if not finished.done():
                    finished.set_result(error)

            loop.call_soon_threadsafe(resolve)

        with io.BytesIO(pcm) as stream:
            voice.play(discord.PCMAudio(stream), after=finish)
            try:
                error = await asyncio.shield(finished)
            except asyncio.CancelledError:
                voice.stop()
                try:
                    await asyncio.wait_for(finished, timeout=5)
                except TimeoutError:
                    log.warning("Discord audio player did not stop within five seconds")
                raise
            if error is not None:
                raise error
