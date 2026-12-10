from aiogram import Router, F
from aiogram.filters import Command
from aiogram.types import Message, CallbackQuery
from config import settings
from keyboards.menus import main_menu

router = Router()

def is_admin(user_id):
    return settings.admin_id and user_id == settings.admin_id

@router.message(Command("admin"))
async def admin_panel(message: Message, db):
    if not is_admin(message.from_user.id):
        return
    users = await db.fetchone("SELECT COUNT(*) AS n FROM users")
    pending = await db.fetchone("SELECT COUNT(*) AS n FROM payment_requests WHERE status='pending'")
    feedback = await db.fetchone("SELECT COUNT(*) AS n FROM feedback")
    await message.answer(f"<b>Панель администратора</b>\nПользователей: {users['n']}\nЗаявок ожидают: {pending['n']}\nОтветов на практики: {feedback['n']}\n\nКоманды:\n/payments — последние заявки\n/users — список пользователей\n/feedback — обратная связь\n/broadcast Текст — рассылка с учётом согласия.")

@router.message(Command("payments"))
async def payments(message: Message, db):
    if not is_admin(message.from_user.id): return
    rows = await db.fetchall("SELECT * FROM payment_requests ORDER BY id DESC LIMIT 20")
    if not rows: await message.answer("Заявок пока нет."); return
    for r in rows:
        await message.answer(f"#{r['id']} user={r['user_id']} {r['product_id']} {r['amount']} ₽ — {r['status']}")

@router.callback_query(F.data.startswith("admin:"))
async def review_payment(c: CallbackQuery, db):
    if not is_admin(c.from_user.id):
        await c.answer("Нет доступа", show_alert=True); return
    _, action, raw_id = c.data.split(":")
    request_id = int(raw_id)
    row = await db.fetchone("SELECT * FROM payment_requests WHERE id=? AND status='pending'", (request_id,))
    if not row:
        await c.answer("Заявка уже обработана", show_alert=True); return
    if action == "approve":
        await db.execute("UPDATE payment_requests SET status='approved',reviewed_at=datetime('now'),reviewed_by=? WHERE id=?", (c.from_user.id,request_id))
        await db.grant(row["user_id"], row["product_id"])
        await c.bot.send_message(row["user_id"], "Оплата подтверждена 💛 Твой звукокод «Заземление» уже доступен.")
        await deliver_grounding(c.bot, row["user_id"])
        await c.message.edit_text(f"Заявка #{request_id}: оплата подтверждена.")
    else:
        await db.execute("UPDATE payment_requests SET status='rejected',reviewed_at=datetime('now'),reviewed_by=? WHERE id=?", (c.from_user.id,request_id))
        await c.bot.send_message(row["user_id"], "Не удалось подтвердить оплату. Пожалуйста, свяжись с Анной для уточнения.")
        await c.message.edit_text(f"Заявка #{request_id}: отклонена.")
    await c.answer()

async def deliver_grounding(bot, user_id):
    from pathlib import Path
    from aiogram.types import FSInputFile
    from services.catalog import PAID, media_path
    p = PAID["grounding"]
    await bot.send_message(user_id, f"<b>{p['title']}</b>\n\n{p['recommendations']}")
    audio = media_path(p["audio"])
    if audio.exists():
        await bot.send_audio(user_id, FSInputFile(audio))
    else:
        await bot.send_message(user_id, "Аудиофайл пока не добавлен. Положите его в media/audio/grounding.mp3.")

@router.message(Command("users"))
async def users(message: Message, db):
    if not is_admin(message.from_user.id): return
    rows = await db.fetchall("SELECT user_id,username,first_name,joined_at FROM users ORDER BY joined_at DESC LIMIT 50")
    await message.answer("Последние пользователи:\n" + ("\n".join(f"{r['user_id']} @{r['username'] or '-'} {r['first_name'] or ''}" for r in rows) or "Пока нет."))

@router.message(Command("feedback"))
async def feedback(message: Message, db):
    if not is_admin(message.from_user.id): return
    rows = await db.fetchall("SELECT * FROM feedback ORDER BY id DESC LIMIT 30")
    await message.answer("\n".join(f"#{r['id']} user {r['user_id']}: {r['answer']} ({r['created_at']})" for r in rows) or "Ответов пока нет.")

@router.message(Command("broadcast"))
async def broadcast(message: Message, db):
    if not is_admin(message.from_user.id): return
    body = (message.text or "").partition(" ")[2].strip()
    if not body:
        await message.answer("Формат: /broadcast Текст сообщения"); return
    recipients = await db.fetchall("SELECT user_id FROM users WHERE marketing_consent=1")
    sent = 0
    for r in recipients:
        try:
            await message.bot.send_message(r["user_id"], body)
            sent += 1
        except Exception:
            pass
    await message.answer(f"Рассылка завершена: отправлено {sent} из {len(recipients)} согласившихся пользователей.")
