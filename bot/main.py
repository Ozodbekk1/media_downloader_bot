import asyncio
import logging
import os
import shutil
import sys

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.types import BotCommand

from . import config
from .db import db
from .handlers import State, router


async def auto_update():
    """Upgrade yt-dlp/gallery-dl; if updated, exit when idle so Docker restarts us."""
    if config.UPDATE_HOURS <= 0:
        return
    while True:
        await asyncio.sleep(config.UPDATE_HOURS * 3600)
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "pip", "install", "-U", "-q",
            "yt-dlp[default,curl-cffi]", "gallery-dl", "shazamio",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        out = (await proc.communicate())[0].decode(errors="ignore")
        logging.info("auto-update: %s", out.strip()[-200:] or "up to date")
        if "Successfully installed" in out:
            while State.active:
                await asyncio.sleep(5)
            logging.info("restarting to load new versions")
            os._exit(0)


async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    shutil.rmtree(config.TMP_DIR, ignore_errors=True)
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    await db.init()

    if config.API_SERVER:
        session = AiohttpSession(api=TelegramAPIServer.from_base(config.API_SERVER, is_local=True), timeout=1800)
    else:
        session = AiohttpSession(timeout=300)
    bot = Bot(config.BOT_TOKEN, session=session, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(router)

    await bot.set_my_commands([
        BotCommand(command="start", description="Start"),
        BotCommand(command="lang", description="Language / Til / Язык"),
    ])
    asyncio.create_task(auto_update())
    logging.info("Bot started (limit %s MB, local api: %s)", config.MAX_FILE_MB, bool(config.API_SERVER))
    try:
        await dp.start_polling(bot)
    finally:
        await bot.session.close()
        await db.close()


if __name__ == "__main__":
    asyncio.run(main())
