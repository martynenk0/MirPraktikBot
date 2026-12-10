from pathlib import Path
from aiogram import Router, F
from aiogram.filters import CommandStart
from aiogram.types import Message, CallbackQuery, FSInputFile
from config import settings, BASE_DIR
from keyboards.menus import main_menu, free_menu, paid_menu, back_menu, payment_menu, payment_start_menu
from services.catalog import FREE, PAID, media_path

router = Router()

WELCOME = """Приветствую тебя в моём канале звуковых и сенсорных практик 💫

Я — Анна Хатор.

Проводить звуковые частоты и звукокоды — мой природный дар.

Я пою на древнем языке, который напрямую влияет на состояние человека.

Я дипломированный психолог, аромапсихолог и звукотерапевт.
Опыт работы — 8 лет.
Эксперт телеканала «Психология» (Москва).

Сотрудничаю с отелями премиум-класса и wellness-центрами Крыма: Mriya Resort & Spa, Luciano Wellness, «Благость», «Дана».

Также обучаю профессии «Аромапсихолог».

Через звукокоды и нейроароматы я помогаю возвращать:
— энергию жизни
— внутреннюю тишину
— ясный голос интуиции

Если ты чувствуешь, что силы на исходе,
внутри постоянный шум,
а интуиция почти не слышна —
это можно изменить.

Рада, что ты здесь 💖"""

ABOUT = """Анна Хатор — дипломированный психолог, аромапсихолог и звукотерапевт.
Опыт работы — 8 лет. Эксперт телеканала «Психология» (Москва).
Сотрудничает с Mriya Resort & Spa, Luciano Wellness, «Благость», «Дана».
Обучает профессии «Аромапсихолог»."""

async def show_welcome(message: Message):
    photo = BASE_DIR / "media" / "images" / "anna.jpg"
    if photo.exists():
        await message.answer_photo(FSInputFile(photo), caption=WELCOME)
    else:
        await message.answer(WELCOME)
    await message.answer("Выбери, с чего начнём:", reply_markup=main_menu())

async def send_practice(message_or_callback, db, practice_id):
    data = FREE.get(practice_id)
    if not data:
        return
    user_id = message_or_callback.from_user.id
    text = f"<b>{data['title']}</b>\n\n{data['description']}\n\n<b>Для чего:</b>\n{data['purpose']}\n\n<b>Рекомендации:</b>\n{data['recommendations']}"
    target = message_or_callback.message if isinstance(message_or_callback, CallbackQuery) else message_or_callback
    await target.answer(text)
    audio = media_path(data["audio"]) if data.get("audio") else None
    if audio and audio.exists():
        await target.answer_audio(FSInputFile(audio))
    elif practice_id == "activation":
        await target.answer("Аудиофайл пока не добавлен. Положите его в media/audio/activation.mp3.")
    else:
        await target.answer("Аудиоматериалы этой практики будут добавлены позднее.")
    await db.grant(user_id, practice_id)
    await db.schedule(user_id, "feedback", settings.feedback_delay_minutes, practice_id)
    await db.schedule(user_id, "discover", 3 * 24 * 60, practice_id)

@router.message(CommandStart())
async def start(message: Message, db):
    existed = await db.fetchone("SELECT 1 FROM users WHERE user_id=?", (message.from_user.id,))
    await db.upsert_user(message.from_user)
    args = (message.text or "").partition(" ")[2].strip()
    first_seen = existed is None
    if first_seen:
        await show_welcome(message)
    if args in FREE:
        await send_practice(message, db, args)
    elif args == "grounding":
        item = PAID["grounding"]
        await message.answer(
            f"<b>{item['title']}</b>\n\n{item['description']}\n\n"
            f"<b>Для каких состояний:</b>\n{item['purpose']}\n\n"
            f"<b>Стоимость: {item['price']} ₽</b>",
            reply_markup=payment_start_menu())
    elif not args and not first_seen:
        await message.answer("С возвращением 💫", reply_markup=main_menu())

@router.callback_query(F.data == "home")
async def home(c: CallbackQuery):
    await c.message.answer("Главное меню:", reply_markup=main_menu())
    await c.answer()

@router.callback_query(F.data == "free:list")
async def free_list(c: CallbackQuery):
    await c.message.answer("Бесплатные практики:", reply_markup=free_menu()); await c.answer()

@router.callback_query(F.data.startswith("free:"))
async def free_item(c: CallbackQuery, db):
    await send_practice(c, db, c.data.split(":",1)[1]); await c.answer()

@router.callback_query(F.data == "paid:list")
async def paid_list(c: CallbackQuery):
    await c.message.answer("Платные практики:", reply_markup=paid_menu()); await c.answer()

@router.callback_query(F.data.startswith("paid:"))
async def paid_item(c: CallbackQuery):
    key = c.data.split(":",1)[1]
    item = PAID.get(key)
    if not item:
        await c.answer(); return
    if key == "session":
        await c.message.answer(f"<b>{item['title']}</b>\n\n{item['description']}\n\n<a href=\"{settings.session_url}\">Связаться с Анной</a>", reply_markup=back_menu())
    elif key == "intuition":
        await c.message.answer(f"<b>{item['title']}</b>\n\n{item['description']}", reply_markup=back_menu())
    else:
        await c.message.answer(f"<b>{item['title']}</b>\n\n{item['description']}\n\n<b>Для каких состояний:</b>\n{item['purpose']}\n\n<b>Что входит:</b>\n{item['includes']}\n\n<b>Рекомендации:</b>\n{item['recommendations']}\n\n<b>Стоимость: {item['price']} ₽</b>", reply_markup=payment_menu())
    await c.answer()

@router.callback_query(F.data == "pay:details")
async def payment_details(c: CallbackQuery):
    await c.message.answer("Реквизиты для оплаты:\\n\\n" + settings.payment_details +
                           "\\n\\nПосле перевода нажми «Я оплатил(а)». Анна проверит оплату вручную.",
                           reply_markup=payment_menu())
    await c.answer()

@router.callback_query(F.data == "pay:claim")
async def payment_claim(c: CallbackQuery, db):
    item = PAID["grounding"]
    existing = await db.fetchone(
        "SELECT id FROM payment_requests WHERE user_id=? AND product_id='grounding' AND status='pending' ORDER BY id DESC LIMIT 1",
        (c.from_user.id,))
    request_id = existing["id"] if existing else await db.execute(
        "INSERT INTO payment_requests(user_id,product_id,amount,status,created_at) VALUES(?,?,?,?,datetime('now'))",
        (c.from_user.id, "grounding", item["price"], "pending"))
    await c.message.answer("Заявка на проверку оплаты отправлена Анне. После подтверждения бот пришлёт практику.",
                           reply_markup=back_menu())
    if settings.admin_id and not existing:
        from keyboards.menus import admin_payment
        try:
            await c.bot.send_message(settings.admin_id,
              f"Новая заявка #{request_id}\\nПользователь: {c.from_user.full_name} (@{c.from_user.username or 'нет'})\\nПродукт: Заземление — 888 ₽",
              reply_markup=admin_payment(request_id))
        except Exception:
            pass
    await c.answer("Заявка создана")

@router.callback_query(F.data == "contact")
async def contact(c: CallbackQuery):
    await c.message.answer(f"Связаться с Анной: {settings.session_url}", reply_markup=back_menu()); await c.answer()

@router.callback_query(F.data == "about")
async def about(c: CallbackQuery):
    photo = BASE_DIR / "media" / "images" / "anna.jpg"
    if photo.exists():
        await c.message.answer_photo(FSInputFile(photo), caption=ABOUT, reply_markup=back_menu())
    else:
        await c.message.answer(ABOUT, reply_markup=back_menu())
    await c.answer()

@router.callback_query(F.data == "mine")
async def mine(c: CallbackQuery, db):
    rows = await db.fetchall("SELECT product_id, acquired_at FROM entitlements WHERE user_id=? ORDER BY acquired_at DESC", (c.from_user.id,))
    names = {**{k:v["title"] for k,v in FREE.items()}, **{k:v["title"] for k,v in PAID.items()}}
    if not rows:
        await c.message.answer("Пока ты ещё не получал(а) практики. Начни с бесплатных 💫", reply_markup=main_menu())
    else:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        buttons = [
            [InlineKeyboardButton(text="Повторить: " + names.get(r["product_id"], r["product_id"]),
                                  callback_data="again:" + r["product_id"])]
            for r in rows
        ]
        buttons.append([InlineKeyboardButton(text="В главное меню", callback_data="home")])
        await c.message.answer("<b>Твои практики:</b> Выбери, что хочешь получить повторно.",
                               reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))
    await c.answer()

@router.callback_query(F.data.startswith("again:"))
async def repeat_practice(c: CallbackQuery, db):
    pid = c.data.split(":", 1)[1]
    if pid in FREE:
        await send_practice(c, db, pid)
    elif pid == "grounding" and await db.has_access(c.from_user.id, "grounding"):
        from handlers.admin import deliver_grounding
        await deliver_grounding(c.bot, c.from_user.id)
    else:
        await c.answer("Нет доступа к этому материалу", show_alert=True)
        return
    await c.answer()

@router.callback_query(F.data == "reminders")
async def reminders(c: CallbackQuery, db):
    row = await db.fetchone("SELECT reminders_enabled,marketing_consent FROM users WHERE user_id=?", (c.from_user.id,))
    enabled = bool(row and row["reminders_enabled"])
    await c.message.answer("Напоминания сейчас: " + ("включены" if enabled else "выключены") +
      "\nЧтобы изменить настройку, используй команду /reminders_on или /reminders_off.\nРассылки новостей включаются отдельно командой /marketing_on или /marketing_off.")
    await c.answer()

@router.message(F.text.in_({"/reminders_on","/reminders_off","/marketing_on","/marketing_off"}))
async def preferences(message: Message, db):
    mapping = {"/reminders_on":("reminders_enabled",1,"Напоминания включены."),
               "/reminders_off":("reminders_enabled",0,"Напоминания выключены."),
               "/marketing_on":("marketing_consent",1,"Согласие на новости включено."),
               "/marketing_off":("marketing_consent",0,"Согласие на новости отключено.")}
    col,val,response = mapping[message.text]
    await db.execute(f"UPDATE users SET {col}=? WHERE user_id=?", (val,message.from_user.id))
    await message.answer(response, reply_markup=main_menu())

@router.callback_query(F.data.startswith("fb:"))
async def feedback(c: CallbackQuery, db):
    answer = c.data.split(":",1)[1]
    await db.execute("INSERT INTO feedback(user_id,practice_id,answer,created_at) VALUES(?,?,?,datetime('now'))",
                     (c.from_user.id, "recent", answer))
    await c.message.answer("Спасибо, что поделился(ась) 💛 Если хочешь, можешь написать Анне подробнее.", reply_markup=main_menu())
    await c.answer("Ответ сохранён")
