from dataclasses import dataclass
from pathlib import Path

import aiosqlite


@dataclass(frozen=True)
class PersonalSettings:
    language: str = "en"
    voice: str = "default"
    speed: int = 0
    pitch: int = 0
    volume: int = 100


@dataclass(frozen=True)
class ServerSettings:
    cooldown: int = 3
    max_length: int = 350
    say_access: str = "everyone"


class Settings:
    def __init__(self, path: Path):
        self.path = path
        self.db: aiosqlite.Connection

    async def __aenter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = await aiosqlite.connect(self.path, isolation_level=None)
        try:
            await self.db.executescript("""
                CREATE TABLE IF NOT EXISTS personal (
                    guild_id INTEGER NOT NULL,
                    user_id INTEGER NOT NULL,
                    language TEXT NOT NULL DEFAULT 'en',
                    voice TEXT NOT NULL DEFAULT 'default',
                    speed INTEGER NOT NULL DEFAULT 0,
                    pitch INTEGER NOT NULL DEFAULT 0,
                    volume INTEGER NOT NULL DEFAULT 100,
                    PRIMARY KEY (guild_id, user_id)
                );
                CREATE TABLE IF NOT EXISTS server (
                    guild_id INTEGER PRIMARY KEY,
                    cooldown INTEGER NOT NULL DEFAULT 3,
                    max_length INTEGER NOT NULL DEFAULT 350,
                    say_access TEXT NOT NULL DEFAULT 'everyone'
                );
                CREATE TABLE IF NOT EXISTS allowlist (
                    guild_id INTEGER NOT NULL,
                    kind TEXT NOT NULL CHECK (kind IN ('channel', 'user')),
                    target_id INTEGER NOT NULL,
                    PRIMARY KEY (guild_id, kind, target_id)
                );
            """)
            async with self.db.execute("PRAGMA table_info(server)") as cursor:
                columns = {row[1] for row in await cursor.fetchall()}
            if "say_access" not in columns:
                await self.db.execute("ALTER TABLE server ADD COLUMN say_access TEXT NOT NULL DEFAULT 'everyone'")
        except BaseException:
            await self.db.close()
            raise
        return self

    async def __aexit__(self, *exc):
        await self.db.close()

    async def personal(self, guild_id: int, user_id: int, **changes) -> PersonalSettings:
        if not changes or all(value is None for value in changes.values()):
            async with self.db.execute("""
                SELECT language, voice, speed, pitch, volume FROM personal
                WHERE guild_id = ? AND user_id = ?
            """, (guild_id, user_id)) as cursor:
                row = await cursor.fetchone()
                return PersonalSettings(*row) if row else PersonalSettings()
        async with self.db.execute("""
            INSERT INTO personal (guild_id, user_id, language, voice, speed, pitch, volume)
            VALUES (:guild_id, :user_id, COALESCE(:language, 'en'),
                    COALESCE(:voice, 'default'), COALESCE(:speed, 0),
                    COALESCE(:pitch, 0), COALESCE(:volume, 100))
            ON CONFLICT (guild_id, user_id) DO UPDATE SET
                language = COALESCE(:language, language),
                voice = COALESCE(:voice, voice),
                speed = COALESCE(:speed, speed),
                pitch = COALESCE(:pitch, pitch),
                volume = COALESCE(:volume, volume)
            RETURNING language, voice, speed, pitch, volume
        """, dict.fromkeys(PersonalSettings.__dataclass_fields__) | changes |
            {"guild_id": guild_id, "user_id": user_id}) as cursor:
            return PersonalSettings(*(await cursor.fetchone()))

    async def server(self, guild_id: int, cooldown=None, max_length=None, say_access=None) -> ServerSettings:
        if cooldown is None and max_length is None and say_access is None:
            async with self.db.execute("""
                SELECT cooldown, max_length, say_access FROM server WHERE guild_id = ?
            """, (guild_id,)) as cursor:
                row = await cursor.fetchone()
                return ServerSettings(*row) if row else ServerSettings()
        async with self.db.execute("""
            INSERT INTO server (guild_id, cooldown, max_length, say_access)
            VALUES (:guild_id, COALESCE(:cooldown, 3), COALESCE(:max_length, 350), COALESCE(:say_access, 'everyone'))
            ON CONFLICT (guild_id) DO UPDATE SET
                cooldown = COALESCE(:cooldown, cooldown),
                max_length = COALESCE(:max_length, max_length),
                say_access = COALESCE(:say_access, say_access)
            RETURNING cooldown, max_length, say_access
        """, {"guild_id": guild_id, "cooldown": cooldown, "max_length": max_length, "say_access": say_access}) as cursor:
            return ServerSettings(*(await cursor.fetchone()))

    async def set_allowed(self, guild_id: int, kind: str, target_id: int, allowed: bool):
        if allowed:
            sql = "INSERT OR IGNORE INTO allowlist VALUES (?, ?, ?)"
        else:
            sql = "DELETE FROM allowlist WHERE guild_id = ? AND kind = ? AND target_id = ?"
        async with self.db.execute(sql, (guild_id, kind, target_id)):
            pass

    async def allowed(self, guild_id: int, kind: str, target_id: int) -> bool:
        async with self.db.execute("""
            SELECT 1 FROM allowlist WHERE guild_id = ? AND kind = ? AND target_id = ?
        """, (guild_id, kind, target_id)) as cursor:
            return await cursor.fetchone() is not None

    async def allowlist(self, guild_id: int, kind: str, offset: int):
        async with self.db.execute("""
            SELECT target_id FROM allowlist WHERE guild_id = ? AND kind = ?
            ORDER BY target_id LIMIT 21 OFFSET ?
        """, (guild_id, kind, offset)) as cursor:
            return [row[0] for row in await cursor.fetchall()]
