import asyncio
import logging
from aiogram import Bot
from config import settings
from keyboards.menus import feedback_menu, main_menu

log = logging.getLogger(__name__)

async def reminder_worker(bot: Bot, db):
    while True:
        try:
            jobs = await db.due_jobs()
            for job in jobs:
                # Mark first to prevent duplicate delivery after concurrent polling.
                await db.mark_job(job["id"], "processing")
                user = await db.fetchone("SELECT reminders_enabled FROM users WHERE user_id=?", (job["user_id"],))
                if not user or not user["reminders_enabled"]:
                    await db.mark_job(job["id"], "skipped")
                    continue
                try:
                    if job["kind"] == "feedback":
                        await bot.send_message(job["user_id"],
                          "Как тебе практика? Удалось погрузиться в звучание? Поделись, что ты почувствовал(а) после прослушивания",
                          reply_markup=feedback_menu())
                    elif job["kind"] == "discover":
                        await bot.send_message(job["user_id"],
                          "Если захочется продолжить знакомство со звучанием, загляни в бесплатные практики 💫",
                          reply_markup=main_menu())
                    await db.mark_job(job["id"], "sent")
                except Exception:
                    log.exception("Не удалось отправить отложенное сообщение")
                    await db.mark_job(job["id"], "pending")
        except Exception:
            log.exception("Ошибка обработчика напоминаний")
        await asyncio.sleep(settings.reminder_poll_seconds)
