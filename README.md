# Discord TTS VC

Use `/say` with the `text` option to speak in a Discord voice channel. The bot detects English or Vietnamese from the whole message and uses one voice throughout. Short, ambiguous, or unsupported-language text uses your preferred language. If Edge TTS returns no audio for the selected voice, the bot tries the other voice for that language.

**Privacy.** The bot sends queued speech text to Microsoft's online TTS service through [Edge TTS](https://github.com/rany2/edge-tts). The bot keeps queued text and generated audio in memory and stores settings and allowlist IDs in SQLite. Discord retains the original chat message according to its own policies.

## Set up the Discord application

1. Create an application and bot in the [Discord Developer Portal](https://discord.com/developers/applications).
2. Use a server install link with the `bot` and `applications.commands` scopes. Grant **View Channels**, **Send Messages**, **Connect**, and **Speak** in the channels the bot should use.
3. Create or open `.env` next to `bot.py` and paste your token after `DISCORD_TOKEN=`. Git ignores this file. You can also set the `DISCORD_TOKEN` environment variable, which takes precedence over the file.

## Run locally

Install Python 3.11 or newer and FFmpeg. Make `ffmpeg` available on `PATH`, or set `FFMPEG_BINARY` to its full path. Windows uses the Opus library bundled with discord.py. On Linux or macOS install libopus, or set `OPUS_LIBRARY` to a compatible library file. The [discord.py voice extra](https://discordpy.readthedocs.io/en/stable/intro.html#installing) pulls in PyNaCl and Discord's DAVE voice support.

```powershell
python -m venv .venv
& .venv/Scripts/python.exe -m pip install -r requirements.txt
# Optional for testing commands on one server
# $env:DISCORD_TEST_GUILD = "123456789012345678"
& .venv/Scripts/python.exe bot.py
```

On Linux or macOS use `.venv/bin/python`. Without `DISCORD_TEST_GUILD`, the bot syncs slash commands globally. The database defaults to `data/settings.sqlite3`. Override it with `TTS_DATABASE` if needed.

Run `python bot.py --debug` for verbose command, queue, voice selection, and playback logs. Supported terminals show INFO in blue, WARNING in yellow, and ERROR in red.

## Use the bot

An administrator adds a text channel with `/config channel` and a member with `/config user`, setting `allow` to `True` for each. Both entries are required, including for admins who use `/say`. Use `/config allowlist` to review entries or set `allow` to `False` to revoke access for future submissions.

The admin enters the voice channel, runs `/join` to enable speech. Allowlisted members in that voice channel can now run `/say` from an allowlisted text channel. The defaults are a three-second cooldown per user, 350 characters per message, and up to 25 waiting messages per server.

| Command | Behavior |
| --- | --- |
| `/join`, `/leave` | Connect to the admin's voice channel or disconnect and discard speech. |
| `/say` | Queue the supplied text for speech. |
| `/pause`, `/resume` | Pause or resume the current audio. |
| `/queue` | Show playback status and the number of waiting messages. |
| `/clear-queue` | Remove waiting messages. Current speech can finish. |
| `/config personal` | View or set your voice style, speed, pitch, volume, and fallback language for this server. |
| `/config server` | View or set the server's cooldown and character limit. |

Voice and playback controls and server settings require Administrator permission. Personal settings and queue status are available to server members. Leaving, being disconnected by a moderator, or being moved stops current speech and clears the queue. After a disconnect, use `/join` to start again. Settings persist across restarts.

## Deploy with Docker

Run one container per bot token on a host with outbound access to Discord's gateway and voice servers and to the Edge TTS service. Export `DISCORD_TOKEN` in the host session or inject it through the host's secret manager.

```sh
docker build -t discord-tts-vc .
docker run -d --name discord-tts-vc --restart unless-stopped \
  --env DISCORD_TOKEN --mount source=discord-tts-data,target=/app/data discord-tts-vc
```

## Test

Run `python -m unittest discover -s tests -v` in the virtual environment. For a live smoke test, install the bot in a test server and submit one full English sentence and one full Vietnamese sentence from an allowlisted account. Verify FIFO order, pause and resume, clear pending speech, and stop playback. Check that an account or text channel outside the allowlists cannot queue speech.
