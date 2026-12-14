import time
from pathlib import Path

import aiosqlite

from . import config
from .i18n import LANGS

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, username TEXT, lang TEXT, joined INTEGER, last_seen INTEGER);
CREATE TABLE IF NOT EXISTS cache(key TEXT, idx INTEGER, file_id TEXT, kind TEXT, caption TEXT, PRIMARY KEY(key, idx));
CREATE TABLE IF NOT EXISTS links(token TEXT PRIMARY KEY, url TEXT);
CREATE TABLE IF NOT EXISTS songs(token TEXT PRIMARY KEY, data TEXT);
CREATE TABLE IF NOT EXISTS logs(ts INTEGER, user_id INTEGER, platform TEXT, quality TEXT, ok INTEGER, error TEXT);
"""


class DB:
    def __init__(self, path: str):
        self.path = path
        self.conn: aiosqlite.Connection | None = None

    async def init(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.executescript(SCHEMA)
        await self.conn.commit()

    async def close(self):
        if self.conn:
            await self.conn.close()

    async def touch_user(self, u) -> str:
        now = int(time.time())
        code = (u.language_code or "en")[:2]
        default = code if code in LANGS else "en"
        await self.conn.execute(
            "INSERT INTO users(id,username,lang,joined,last_seen) VALUES(?,?,?,?,?) "
            "ON CONFLICT(id) DO UPDATE SET username=excluded.username,last_seen=excluded.last_seen",
            (u.id, u.username, default, now, now),
        )
        await self.conn.commit()
        cur = await self.conn.execute("SELECT lang FROM users WHERE id=?", (u.id,))
        return (await cur.fetchone())[0]

    async def set_lang(self, uid: int, lang: str):
        await self.conn.execute("UPDATE users SET lang=? WHERE id=?", (lang, uid))
        await self.conn.commit()

    async def cache_get(self, key: str):
        cur = await self.conn.execute(
            "SELECT kind,file_id,caption FROM cache WHERE key=? ORDER BY idx", (key,)
        )
        rows = await cur.fetchall()
        if not rows:
            return None, None
        return [(k, f) for k, f, _ in rows], rows[0][2]

    async def cache_put(self, key: str, items, caption: str):
        await self.conn.execute("DELETE FROM cache WHERE key=?", (key,))
        await self.conn.executemany(
            "INSERT INTO cache(key,idx,file_id,kind,caption) VALUES(?,?,?,?,?)",
            [(key, i, f, k, caption if i == 0 else None) for i, (k, f) in enumerate(items)],
        )
        await self.conn.commit()

    async def log(self, uid: int, platform: str, quality: str, ok: bool, error: str = ""):
        await self.conn.execute(
            "INSERT INTO logs VALUES(?,?,?,?,?,?)",
            (int(time.time()), uid, platform, quality, int(ok), error[:200]),
        )
        await self.conn.commit()

    async def link_put(self, token: str, url: str):
        await self.conn.execute("INSERT OR IGNORE INTO links VALUES(?,?)", (token, url))
        await self.conn.commit()

    async def link_get(self, token: str) -> str | None:
        cur = await self.conn.execute("SELECT url FROM links WHERE token=?", (token,))
        row = await cur.fetchone()
        return row[0] if row else None

    async def song_get(self, token: str) -> str | None:
        cur = await self.conn.execute("SELECT data FROM songs WHERE token=?", (token,))
        row = await cur.fetchone()
        return row[0] if row else None

    async def song_put(self, token: str, data: str):
        await self.conn.execute("INSERT OR REPLACE INTO songs VALUES(?,?)", (token, data))
        await self.conn.commit()

    async def user_ids(self) -> list[int]:
        cur = await self.conn.execute("SELECT id FROM users")
        return [r[0] for r in await cur.fetchall()]

    async def stats(self) -> dict:
        q = self.conn.execute
        users = (await (await q("SELECT COUNT(*) FROM users")).fetchone())[0]
        day = int(time.time()) - 86400
        today_users = (await (await q("SELECT COUNT(*) FROM users WHERE last_seen>?", (day,))).fetchone())[0]
        ok, fail = (await (await q("SELECT COALESCE(SUM(ok),0), COALESCE(SUM(1-ok),0) FROM logs WHERE ts>?", (day,))).fetchone())
        rows = await (await q(
            "SELECT platform, SUM(ok), SUM(1-ok) FROM logs WHERE ts>? GROUP BY platform ORDER BY 2 DESC", (day,)
        )).fetchall()
        return {"users": users, "active24": today_users, "ok": ok, "fail": fail, "platforms": rows}


db = DB(config.DB_PATH)
