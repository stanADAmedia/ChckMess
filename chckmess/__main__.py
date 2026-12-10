"""Точка входа: python -m chckmess"""

import asyncio
import logging

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

from .brain import Brain
from .config import load_config
from .db import DB
from .handlers import build_router
from .scheduler import run_scheduler


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    cfg = load_config()

    db = DB(cfg.db_path)
    await db.open()

    knowledge = cfg.knowledge_path.read_text(encoding="utf-8") if cfg.knowledge_path.exists() else ""
    brain = Brain(model=cfg.model, effort=cfg.effort, owner_name=cfg.owner_name, knowledge=knowledge)

    bot = Bot(cfg.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(build_router(cfg, db, brain))

    scheduler = asyncio.create_task(run_scheduler(bot, cfg, db))
    try:
        try:
            await bot.send_message(cfg.owner_id, "🟢 Ассистент запущен и следит за группой. /help")
        except Exception:
            logging.warning("Не смог написать владельцу: проверьте OWNER_ID и нажмите /start в личке с ботом")
        await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
    finally:
        scheduler.cancel()
        await db.close()
        await bot.session.close()


if __name__ == "__main__":
    asyncio.run(main())
