import asyncio
import logging
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from config import settings
from database import Database
from handlers import user, admin
from services.scheduler import reminder_worker

async def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not settings.bot_token:
        raise RuntimeError("BOT_TOKEN не задан. Скопируйте .env.example в .env и добавьте токен.")
    db = Database(settings.database_path)
    await db.init()
    bot = Bot(settings.bot_token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp["db"] = db
    dp.include_router(admin.router)
    dp.include_router(user.router)
    worker = asyncio.create_task(reminder_worker(bot, db))
    try:
        await dp.start_polling(bot)
    finally:
        worker.cancel()
        await bot.session.close()

if __name__ == "__main__":
    asyncio.run(main())
