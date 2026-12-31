import asyncio
import logging
import html
import os
import re
import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import aiosqlite
from aiohttp import web, ClientSession, ClientTimeout, BasicAuth
from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import Message, CallbackQuery, ChatJoinRequest, InlineKeyboardMarkup, InlineKeyboardButton, ReplyKeyboardMarkup, KeyboardButton, FSInputFile, LabeledPrice, PreCheckoutQuery

BASE = Path(__file__).resolve().parent
BOT_TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID_RAW = os.getenv("ADMIN_ID", "0").strip()
try:
    ADMIN_ID = int(ADMIN_ID_RAW or "0")
except ValueError:
    ADMIN_ID = 0
    logging.warning("ADMIN_ID должен быть числовым Telegram ID; админ-функции отключены.")
SUPPORT_ADMIN_IDS_RAW = os.getenv("SUPPORT_ADMIN_IDS", "").strip()
try:
    SUPPORT_ADMIN_IDS = {
        int(value.strip())
        for value in SUPPORT_ADMIN_IDS_RAW.split(",")
        if value.strip()
    }
except ValueError:
    SUPPORT_ADMIN_IDS = set()
    logging.warning("SUPPORT_ADMIN_IDS должен содержать Telegram ID через запятую.")
if not SUPPORT_ADMIN_IDS and ADMIN_ID:
    SUPPORT_ADMIN_IDS = {ADMIN_ID}
DB_PATH = os.getenv("DATABASE_PATH", str(BASE / "data" / "bot.sqlite3"))
ANNA_LINK = os.getenv("ANNA_TELEGRAM", "https://t.me/HathorAnn")
PAYMENT_DETAILS = os.getenv("PAYMENT_DETAILS", "Реквизиты для оплаты пока не добавлены. Напишите Анне для уточнения.")
PORT = int(os.getenv("PORT", "10000"))

# ============================================================
#  ЮKASSA (платежи в Telegram) — ПЛАТЁЖНЫЙ ТОКЕН АННЫ
#  Получить: @BotFather -> /mybots -> @MirPraktikBot -> Payments -> ЮKassa.
#  ВСТАВИТЬ ТОКЕН АННЫ ВМЕСТО ТЕКСТА В КАВЫЧКАХ НИЖЕ
#  (или задать переменную окружения YOOKASSA_PROVIDER_TOKEN на Render).
# ============================================================
YOOKASSA_PROVIDER_TOKEN = os.getenv("YOOKASSA_PROVIDER_TOKEN", "ВСТАВЬТЕ_ТОКЕН_АННЫ_СЮДА").strip()
# Чеки 54-ФЗ: поставь 1 в переменной YOOKASSA_SEND_RECEIPT, если в ЮKassa Анны включены чеки.
YOOKASSA_SEND_RECEIPT = os.getenv("YOOKASSA_SEND_RECEIPT", "0").strip() == "1"
YOOKASSA_TAX_SYSTEM_CODE = int(os.getenv("YOOKASSA_TAX_SYSTEM_CODE", "6"))  # 6 = НПД (самозанятый)
YOOKASSA_VAT_CODE = int(os.getenv("YOOKASSA_VAT_CODE", "1"))                 # 1 = без НДС

# ============================================================
#  ЮKASSA API (оплата по ссылке): shopId + секретный ключ.
#  Переменные окружения Render с теми же именами имеют приоритет.
#  ВНИМАНИЕ: не выкладывайте этот файл в открытый репозиторий.
# ============================================================
YOOKASSA_SHOP_ID = os.getenv("YOOKASSA_SHOP_ID", "1570984").strip()
YOOKASSA_SECRET_KEY = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
YOOKASSA_API = "https://api.yookassa.ru/v3/payments"
YOOKASSA_POLL_SECONDS = 15
WAITING_EMAIL: dict[int, str] = {}  # user_id -> product_id (только если включены чеки)


def yk_api_enabled() -> bool:
    return bool(YOOKASSA_SHOP_ID and YOOKASSA_SECRET_KEY)


async def yk_request(method: str, url: str, **kwargs) -> dict:
    if not yk_api_enabled():
        # A legacy pending order may still be polled even when API credentials were
        # removed. Reject locally: no provider request, payment change or fulfillment.
        raise RuntimeError("API ЮKassa не настроен: проверьте переменные окружения Render.")
    async with ClientSession(auth=BasicAuth(YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY),
                             timeout=ClientTimeout(total=20)) as session:
        async with session.request(method, url, **kwargs) as resp:
            data = await resp.json(content_type=None)
            if resp.status != 200:
                raise RuntimeError(f"ЮKassa {resp.status}: {data}")
            return data


def yk_enabled() -> bool:
    return bool(YOOKASSA_PROVIDER_TOKEN) and "ВСТАВЬТЕ" not in YOOKASSA_PROVIDER_TOKEN and ":" in YOOKASSA_PROVIDER_TOKEN

# Короткие названия/описания для счёта (лимит Telegram: заголовок 32, описание 255 символов)
INVOICE_INFO = {
    "grounding": ("Звукокод «Заземление»", "Аудио-практика «Заземление»: возвращает в тело, снимает тревожность и усталость."),
    "session": ("Онлайн-сессия + звукокод", "Онлайн-сессия 1–1,5 часа с Анной и персональный звукокод, созданный под тебя."),
    "intuition_capsule": ("Капсула «Интуиция»", "Арома-звуковая капсула «Интуиция»: звукокод, инструкция и арома-масло."),
}
FEEDBACK_DELAY_MINUTES = int(os.getenv("FEEDBACK_DELAY_MINUTES", "1440"))
REMINDER_POLL_SECONDS = max(10, int(os.getenv("REMINDER_POLL_SECONDS", "30")))

# SETUP: numeric ID of Anna's private *channel*, not a username/invite link.
# The invite link must request approval; the bot needs the can_invite_users admin right.
# An unset or malformed setting disables the entire join handler, including retries.
_join_channel = os.getenv("JOIN_REQUEST_CHANNEL_ID", "").strip()
JOIN_REQUEST_CHANNEL_ID = int(_join_channel) if re.fullmatch(r"-[1-9][0-9]{0,15}", _join_channel) else None
if _join_channel and JOIN_REQUEST_CHANNEL_ID is None:
    logging.warning("Некорректный JOIN_REQUEST_CHANNEL_ID: заявки не обрабатываются.")
JOIN_OFFER_1 = "join_offer_1"
JOIN_OFFER_2 = "join_offer_2"


MEDIA_DIRS = {"images", "audio", "video"}


def get_media_path(folder: str, filename: str | None, context: str) -> Path | None:
    """Return a media path from the repository root, logging missing files."""
    if not filename:
        return None
    if folder not in MEDIA_DIRS:
        logging.error("Неизвестная папка медиа для %s: %s", context, folder)
        return None

    path = BASE / folder / filename
    if not path.is_file():
        logging.warning(
            "Медиафайл не найден для %s: %s (ожидаемый путь: %s)",
            context,
            filename,
            path,
        )
        return None
    return path

WELCOME = """Приветствую тебя в моём канале звуковых и сенсорных практик 💫

Я — Анна Хатор.
Проводить звуковые частоты и звукокоды — мой природный дар.

Я пою на древнем языке, который напрямую влияет на состояние человека.

Я дипломированный психолог, аромапсихолог и звукотерапевт.

Опыт работы — 8 лет.
Эксперт телеканала «Психология» (Москва).

Сотрудничаю с отелями премиум-класса и wellness-центрами Крыма: Mriya Resort &amp; Spa, Luciano Wellness, «Благость», «Дана».
Также обучаю профессии «Аромапсихолог».

Через звукокоды и нейроароматы я помогаю возвращать:

🫶 энергию жизни

🫶 внутреннюю тишину

🫶 ясный голос интуиции

Если ты чувствуешь, что силы на исходе, внутри постоянный шум, а интуиция почти не слышна — это можно изменить.

Рада, что ты здесь 🙏"""

ABOUT = """<b>Приветствую тебя в моём канале звуковых и сенсорных практик 💫</b>

<i>Я — Анна Хатор.
Проводить звуковые частоты и звукокоды — мой природный дар.</i>

Я пою на древнем языке, который напрямую влияет на состояние человека.

Я дипломированный психолог, аромапсихолог и звукотерапевт.

Опыт работы — 8 лет.
Эксперт телеканала «Психология» (Москва).

Сотрудничаю с отелями премиум-класса и wellness-центрами Крыма: Mriya Resort &amp; Spa, Luciano Wellness, «Благость», «Дана».
Также обучаю профессии «Аромапсихолог».

Через звукокоды и нейроароматы я помогаю возвращать:

🫶 энергию жизни

🫶 внутреннюю тишину

🫶 ясный голос интуиции

<i>Если ты чувствуешь, что силы на исходе, внутри постоянный шум, а интуиция почти не слышна —это можно изменить.</i>

Рада, что ты здесь 🙏"""

USAGE = """🎶 Рекомендации по использованию:

Слушай в наушниках, лёжа или полулёжа, с закрытыми глазами.
Можно добавить нейроаромат или эфирные масла: розу, сандал, ладан или кедр, если они тебе подходят.

После прослушивания 1–2 минуты полежи в тишине и отметь ощущения в теле и смену состояния.

Позволь звуку быть. Наблюдай за ощущениями и отпускай мысли, если это получается. Ты возьмёшь ровно столько, сколько позволишь себе 💖

Слушай по отклику. После практики обязательно отправь рефлексию: расскажи, что заметил(а) в теле, мыслях и состоянии."""

FREE = {
    "activation": {
        "title": "МОЛИТВА — АКТИВАЦИЯ",
        "description": """Записала её в потоке.

Это не просто слова. Каждое из них — код, который мягко распаковывает новое восприятие себя и жизни.

Звуковой поток создаёт:
💖 состояние присутствия.
💖 состояние покоя и доверия.
💖 замедляет поток мыслей.
💖 меняет восприятие себя и жизни в целом.""",
        "purpose": "Для ежедневного прослушивания и наблюдения за своим состоянием.",
        "recommendations": """🎧 Слушай утром, как только проснулся, это задаст частоту всего дня.

🎧 Слушай в наушниках, в спокойной обстановке, проживай каждое слово.

✔️ Наблюдай, как откликается тело и меняется состояние после практики.

✔️ Для стабильного результата рекомендую ежедневное прослушивание в течение месяца.

✔️ Для усиления практики используй персональный аромат.

‼️ Ежедневно веди рефлексию. Это даст ценность процессу и усилит связь с собой.""",
        "audio": "activation.m4a", "image": None, "video": "molitva.mp4"
    },
    "relaxation": {
        "title": "ЗВУКОКОД РАССЛАБЛЕНИЕ",
        "description": """🧬 Эта частота возвращает человеку спокойную жизненную силу и чувство внутренней опоры, на фоне которых естественно появляются тишина и ясность.

Именно поэтому звукокод так хорошо работает сразу в нескольких направлениях:

🧬 снимает напряжение.

🧬 наполняет энергией.

🧬 создаёт основу для тишины и интуиции.

‼️ Особенно слушать звукокод при:

✔️ Внутреннем сжатии и хроническом напряжении.

✔️ Ощущении «энергии нет, расслабиться не получается».

✔️ Когда человек хочет услышать себя, но внутри слишком шумно.

✔️ После тяжёлого дня или эмоциональной нагрузки.

✔️ Как настройка перед важными решениями или практиками.""",
        "purpose": "Для состояний внутреннего хаоса, тревожности, усталости и ощущения потери внутренней опоры.",
        "recommendations": "Слушай в наушниках в спокойной обстановке. После прослушивания побудь 1–2 минуты в тишине и отметь ощущения в теле.",
        "closing": """✨ РЕКОМЕНДАЦИИ ПО ИСПОЛЬЗОВАНИЮ:
<i>Слушать в наушниках 🎧 лёжа или полулёжа, сидя с закрытыми глазами в спокойной обстановке.</i>
Можно добавить ваш нейроаромат или эфирные масла (роза, сандал, ладан, кедр).
<i>После прослушивания 1–2 минуты просто полежать в тишине и отметить ощущения в теле и смену состояния.</i>
Позволь звуку быть.
Просто пропускай его через себя, наблюдай, отпускай все мысли.
<i>Ты возьмёшь ровно столько, сколько позволишь себе 💖</i>
Слушай по отклику, столько раз, сколько попросит тело.
<i>🪷 Каждое прослушивание работает на новом уровне</i>
‼️ Рефлексия (обратная связь, дневник состояний) после прослушивания обязательна. Таким образом вы даёте ценность процессу и раскрываете связь с собой.""",
        "audio": "relaxation.mp3", "image": "relaxation.png", "video": "relaxation.mp4"
    },
    "pogruzhenie": {
        "title": "Звукокод «Погружение»",
        "description": """Иногда нужно не ещё одно усилие.
А возможность наконец отключиться.
От внешнего шума.
От бесконечного потока мыслей.
От ощущения, что ты постоянно «не здесь».
Звукокод «Погружение» мягко забирает тебя внутрь.
Он помогает:
— отключиться от внешнего
— вернуться в тело
— активировать память души
После практики появляется ощущение глубины и тишины.
Будто ты снова оказался в своём настоящем центре —
там, где не нужно ничего доказывать и объяснять.
Просто быть.
И помнить.

🎶Рекомендации по использованию:

Слушать в наушниках, лёжа или полулёжа с закрытыми глазами.
Можно добавить ваш нейроаромат или эфирные масла (роза, сандал, ладан, кедр).

После прослушивания 1–2 минуты просто полежать в тишине и отметить ощущения в теле и смену состояния.

Позволь звуку быть. Просто пропускай его через себя, наблюдай, отпускай все мысли. Ты возьмёшь ровно столько, сколько позволишь себе 💖

Слушай по отклику, столько раз сколько попросит тело.
Каждое прослушивание работает на новом уровне.

Рефлексия (обратная связь) после прослушивания обязательна. Таким образом вы даёте ценность процессу и раскрываете связь с собой.""",
        "purpose": "Для практики внутреннего внимания.",
        "recommendations": "После прослушивания обязательно отправь рефлексию.",
        "audio": "pogruzhenie.mp3", "image": "pogruzhenie.png", "video": "pogruzhenie.mp4"
    }
}


PAID = {
    "grounding": {
        "title": "Звукокод «Заземление»", "price": 888,
        "description": """Практика — звукокод ЗАЗЕМЛЕНИЯ 🧬🎶

Когда внутри хаос —
мысли скачут, тело будто «не твоё», а тревога сидит где-то в животе или между солнечным сплетением и горлом…

Это потеря заземления.

Звукокод ЗАЗЕМЛЕНИЯ создан именно для таких состояний.

Он мягко, но точно:

✔️ возвращает тебя в тело

✔️ убирает тревожность

✔️ собирает рассеянное внимание

✔️ останавливает хаос мыслей

✔️ снимает усталость

✔️ убирает эмоциональные качели

После практики ЗАЗЕМЛЕНИЯ появляется ощущение:

«Я здесь. Я в теле. Я дома. Я в безопасности».

Если чувствуешь, что не хватает внутренней опоры, постоянно «отлетаешь», эта практика вернёт связь с телом и поможет обрести силу и уверенность.""",
        "purpose": "Для состояний внутреннего хаоса, тревожности, усталости и рассеянного внимания.",
        "includes": "Аудиозвукокод и рекомендации к практике.",
        "recommendations": "Слушай в спокойной обстановке. После практики записывай ощущения в теле, мысли и чувства.",
        "audio": "grounding.mp3", "image": "grounding.png"
    },
    "session": {
        "title": "ОНЛАЙН СЕССИЯ + Персональный Звукокод", "price": 15000,
        "description": """Есть состояния, которые невозможно сдвинуть общими практиками.
Потому, что они слишком личные.
Слишком глубоко свои.
Персональный Звукокод создаётся именно под тебя после онлайн-сессии (1-1,5 часа). На онлайн-сессии мы работаем с состоянием и запросом.

Как проходит работа:
— Онлайн-сессия
— Мягкое погружение, считывание и работа с текущим состоянием.
— Звуковое погружение
— Запись уникального звукокода, который рождается именно под тебя в этот момент

В результате ты получаешь:
— Перезагрузку состояния
— Ясность, опору и тишину
— Рождение в силе
— Личный звукокод, который можно использовать дальше для закрепления и поддержки результата

Это не готовый трек.
Это звуковая частота, которая знает именно тебя.
Инструмент работы с состоянием, который всегда под рукой.

Запись на сессию в лс.""",
        "purpose": "Индивидуальная работа с личным запросом.",
        "includes": "Онлайн-сессия 1–1,5 часа и персональный звукокод.",
        "recommendations": "Запись на сессию — в личные сообщения Анне.", "image": "session.png"
    },
    "intuition_capsule": {
        "title": "Арома-звуковая капсула «ИНТУИЦИЯ. Сила внутренней тишины»", "price": 4800,
        "description": """Внутри тебя уже есть все ответы.

Но большинство из нас привыкли искать их снаружи:
спрашивать советы, ориентироваться на чужое мнение,
забывая, что настоящее знание приходит только с уровня Души.

Когда связь с собой слабая,
мы принимаем решения «как все».
А нужны — свои.

Арома-звуковая капсула
«Интуиция. Сила внутренней тишины»

Это мой авторский продукт —
симбиоз натуральных масел и звуковых частот,
который возвращает тебя в сердце.

Он помогает:
— остановить поток мыслей
— войти во внутреннюю тишину
— восстановить связь с собой
— услышать голос интуиции

Как работает:
ты наносишь арома-масло по инструкции
и слушаешь специальный звуковой поток.
Через обоняние и вибрацию происходит мягкое погружение
в глубину, где рождаются настоящие ответы.

По почте ты получаешь арома-масло.
Звуковой ряд и инструкция приходят онлайн.

Если чувствуешь, что пора вернуть себе внутренний авторитет —
ЖМИ НИЖЕ""",
        "purpose": "Арома-звуковая практика для внутреннего внимания и тишины.",
        "includes": "Арома-масло с доставкой по почте, звукокод «Интуиция» и инструкция онлайн. Звукокод входит в капсулу и отдельно в этом предложении не продаётся.",
        "recommendations": "Стоимость капсулы — 4 800 ₽. После подтверждения оплаты звукокод и инструкция отправляются онлайн, арома-масло — по почте.", "image": "intuition_capsule.png", "audio": "intuition_sound.mp3"
    },
    "intuition_sound": {
        "title": "Звукокод «Интуиция»", "price": None,
        "description": """Этот звуковой поток создан, чтобы вернуть тебя к внутреннему источнику ответов.

Он мягко снижает ментальный шум,
углубляет дыхание
и открывает пространство тишины,
в котором начинает звучать голос Души.

Звукокод помогает:
— остановить поток мыслей
— восстановить связь с собой
— услышать интуитивные подсказки
— принимать решения из ясности, а не из тревоги

Это частота, которая возвращает внутренний авторитет.

Слушай, когда нужно вспомнить,
что все настоящие ответы — уже внутри.""",
        "purpose": "Для практики внутренней тишины и самонаблюдения.",
        "includes": "Звукокод «Интуиция» входит в арома-звуковую капсулу.",
        "recommendations": "Отдельная продажа пока не включена. Звукокод отправляется в составе оплаченной капсулы.", "image": "intuition_sound.png"
    }
}

def kb(rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data=data) for label, data in row]
        for row in rows
    ])

def bottom_menu():
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="Главная"), KeyboardButton(text="Бесплатные практики")],
            [KeyboardButton(text="Платные практики"), KeyboardButton(text="Мои практики")],
            [KeyboardButton(text="Ближайшие мероприятия")],
            [KeyboardButton(text="Обо мне"), KeyboardButton(text="Связаться с Анной")],
            [KeyboardButton(text="Поддержка")]
        ], resize_keyboard=True, is_persistent=True, input_field_placeholder="Выбери раздел")

async def send_welcome(target):
    image = get_media_path("images", "welcome.png", "приветственное сообщение")
    if image:
        await target.answer_photo(FSInputFile(image), caption=WELCOME, reply_markup=bottom_menu())
    else:
        await target.answer(WELCOME, reply_markup=bottom_menu())


async def send_about(target):
    """Send Anna's profile text and introduction video from video/about.me.mp4."""
    await target.answer(ABOUT, reply_markup=bottom_menu())
    video_path = get_media_path("video", "about.me.mp4", "раздел «Обо мне»")
    if video_path:
        await target.answer_video(
            FSInputFile(video_path),
            caption="Небольшое знакомство с Анной Хатор 💛"
        )
    else:
        await target.answer(
            "Видео-знакомство пока недоступно. Попробуй заглянуть позже."
        )

async def get_event_text():
    row = await db.run(
        "SELECT content_value FROM bot_content WHERE content_key='upcoming_event'",
        one=True
    )
    return row["content_value"] if row else ""


EVENT_TEXT = """<b>Звуковая активация памяти Души в день Зимнего Солнцестояния🎶🌞💖</b>

📅 21.12.26
🕐 12:00-14.00 
Москва м. Маяковская

<i>Самый мощный день  и самая длинная ночь года.</i>

<i>Точка, когда природа замирает, а внутри открывается тонкий доступ к древней памяти души - точка пересборки состояния и веток вероятности.</i>

<u>Это звуковая практика, в которой звук становится не просто инструментом расслабления, а ключом к пробуждению спящих кодов.</u>

Через живой голос, вибрации и эфирные масла мы мягко возвращаемся в тело и одновременно касаемся того слоя, где хранится память о том, кто мы есть на самом деле.

Что происходит внутри:
— Ум замедляется.
 — Дыхание становится глубже.
 — Мышечные зажимы растворяются.
 — Появляется ощущение тепла и пространства.
 — Активируется тонкая память и потенциал  Души.
 — Возвращается живой контакт с собой.

Звук работает напрямую с нервной системой и с более глубокими слоями сознания.
 Ему не нужны правильные позы, анализ или контроль.
 Достаточно просто слышать и быть.

После практики остаётся:
 ✔️глубокая тишина,
✔️ясность,
✔️ощущение ДОМА, что тело снова твоё,
 и тихое тепло — будто что-то важное внутри вспомнило себя.
✔️новое состояние силы и опоры на грядущий новый год. 

Если ты чувствуешь,что усталость и напряжение стали фоном,а настоящего контакта с собой давно не было —приходи.


Подробности в лс @HathorAnna
Места ограничены."""

CAPTION_LIMIT = 1024  # лимит Telegram на подпись к видео (считается по видимым символам)


def _visible_len(text: str) -> int:
    """Длина текста без HTML-тегов — так Telegram считает лимит подписи."""
    return len(html.unescape(re.sub(r"<[^>]+>", "", text)))


def split_caption_and_rest(text: str, limit: int = CAPTION_LIMIT):
    """Делит HTML-текст на подпись к видео (<= limit) и остаток.

    Деление идёт только по границам абзацев (пустая строка между ними),
    а в тексте мероприятия форматирующие теги не пересекают абзацы,
    поэтому HTML в обеих частях остаётся корректным. Текст не меняется:
    пустая строка между частями — это сам разделитель абзацев.
    """
    if _visible_len(text) <= limit:
        return text, ""
    blocks = text.split("\n\n")
    caption = blocks[0]
    used = 1
    for block in blocks[1:]:
        candidate = caption + "\n\n" + block
        if _visible_len(candidate) > limit:
            break
        caption = candidate
        used += 1
    rest = "\n\n".join(blocks[used:])
    return caption, rest


async def send_event(target):
    # Подпись к видео ограничена 1024 символами, поэтому начало текста
    # (с заголовка) идёт подписью к видео, а продолжение — следующим
    # сообщением без каких-либо заголовков и разделителей.
    video_path = get_media_path("video", "meropriyatie.mp4", "ближайшее мероприятие")
    if video_path:
        caption, rest = split_caption_and_rest(EVENT_TEXT)
        try:
            await target.answer_video(
                FSInputFile(video_path),
                caption=caption,
                reply_markup=None if rest else bottom_menu(),
            )
        except Exception:
            logging.exception("Не удалось отправить видео мероприятия, отправляю только текст")
        else:
            if rest:
                await target.answer(rest, reply_markup=bottom_menu())
            return
    # Видео нет или оно не отправилось — полный текст одним сообщением (< 4096 символов).
    await target.answer(EVENT_TEXT, reply_markup=bottom_menu())


def main_menu():
    return kb([
        [("Бесплатные практики", "free:list"), ("Платные практики", "paid:list")],
        [("Обо мне", "about"), ("Мои практики", "mine")],
        [("Ближайшие мероприятия", "event")],
        [("Связаться с Анной", "contact"), ("Настройки", "settings")],
        [("Поддержка", "support")]
    ])

def free_menu():
    return kb([
        [("Молитва-активация", "free:activation")],
        [("Звукокод «Расслабление»", "free:relaxation")],
        [("Звукокод «Погружение»", "free:pogruzhenie")],
        [("В главное меню", "home")]
    ])

def paid_menu():
    return kb([
        [("Звукокод «Заземление» — 888 ₽", "paid:grounding")],
        [("Онлайн-сессия + персональный звукокод — 15 000 ₽", "paid:session")],
        [("Арома-звуковая капсула «Интуиция» — 4 800 ₽", "paid:intuition_capsule")],
        [("В главное меню", "home")]
    ])

def back_menu():
    return kb([[("В главное меню", "home")]])

def order_menu(pid):
    return kb([[("Записаться / заказать в личных сообщениях", "order:"+pid)],
               [("К платным практикам", "paid:list")]])

def feedback_menu():
    return kb([
        [("Стало спокойнее", "fb:calm"), ("Почувствовал(а) изменения", "fb:change")],
        [("Пока не заметил(а)", "fb:none"), ("Хочу рассказать подробнее", "fb:detail")]
    ])


def feedback_next_steps():
    return kb([
        [("Посмотреть платные практики", "paid:list")],
        [("Ближайшие мероприятия", "event")],
        [("Связаться с Анной", "contact")],
        [("В главное меню", "home")]
    ])

def payment_menu(pid="grounding"):
    if yk_api_enabled() or yk_enabled():
        return kb([
            [("💳 Оплатить", f"pay:details:{pid}")],
            [("Назад", "paid:list")]
        ])
    return kb([
        [("Реквизиты для оплаты", f"pay:details:{pid}")],
        [("Я оплатил(а)", f"pay:claim:{pid}")],
        [("Назад", "paid:list")]
    ])

def admin_payment_menu(req_id):
    return kb([[("Подтвердить", f"admin:approve:{req_id}"),
                ("Отклонить", f"admin:reject:{req_id}")]])

def utcnow():
    return datetime.now(timezone.utc).isoformat()

class DB:
    def __init__(self, path):
        self.path = path

    async def init(self):
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(self.path) as con:
            await con.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users(
              user_id INTEGER PRIMARY KEY, username TEXT, first_name TEXT,
              joined_at TEXT NOT NULL, reminders_enabled INTEGER NOT NULL DEFAULT 1,
              marketing_consent INTEGER NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS entitlements(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              product_id TEXT NOT NULL, acquired_at TEXT NOT NULL,
              UNIQUE(user_id, product_id));
            CREATE TABLE IF NOT EXISTS feedback(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              practice_id TEXT NOT NULL, answer TEXT NOT NULL, details TEXT,
              created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS payment_requests(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              product_id TEXT NOT NULL, amount INTEGER NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL,
              reviewed_at TEXT, reviewed_by INTEGER);
            CREATE TABLE IF NOT EXISTS jobs(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              kind TEXT NOT NULL, payload TEXT NOT NULL DEFAULT '',
              due_at TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
              created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pending_reflections(
              user_id INTEGER PRIMARY KEY, practice_id TEXT NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pending_support(
              user_id INTEGER PRIMARY KEY, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS support_reply_targets(
              admin_id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS bot_content(
              content_key TEXT PRIMARY KEY, content_value TEXT NOT NULL, updated_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS yookassa_payments(
              id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL,
              product_id TEXT NOT NULL, amount INTEGER NOT NULL,
              telegram_charge_id TEXT UNIQUE, provider_charge_id TEXT,
              created_at TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS yk_orders(
              payment_id TEXT PRIMARY KEY, user_id INTEGER NOT NULL,
              product_id TEXT NOT NULL, amount INTEGER NOT NULL,
              status TEXT NOT NULL DEFAULT 'pending', created_at TEXT NOT NULL);
            CREATE INDEX IF NOT EXISTS idx_jobs_due ON jobs(status,due_at);
            CREATE UNIQUE INDEX IF NOT EXISTS idx_join_offer_once ON jobs(user_id,kind)
              WHERE kind IN ('join_offer_1','join_offer_2');
            CREATE TABLE IF NOT EXISTS join_requests(
              channel_id INTEGER NOT NULL, user_id INTEGER NOT NULL, requested_at INTEGER NOT NULL,
              phase TEXT NOT NULL, retry_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0,
              PRIMARY KEY(channel_id,user_id));
            CREATE INDEX IF NOT EXISTS idx_join_retry ON join_requests(channel_id,phase,retry_at);
            """)
            # Promotional sends are claimed *before* Telegram I/O. If the response was
            # lost, do not re-send on startup. Ordinary reminder jobs retain their policy.
            await con.execute("UPDATE jobs SET status='unknown' WHERE status='dispatching' AND kind IN ('join_offer_1','join_offer_2','discover')")
            await con.execute("UPDATE jobs SET status='unknown' WHERE status='processing' AND kind='discover'")
            await con.execute("UPDATE jobs SET status='pending' WHERE status='processing'")
            await con.commit()

    async def run(self, sql, params=(), one=False, all_rows=False):
        async with aiosqlite.connect(self.path) as con:
            con.row_factory = aiosqlite.Row
            cur = await con.execute(sql, params)
            if one:
                row = await cur.fetchone()
                return dict(row) if row else None
            if all_rows:
                return [dict(r) for r in await cur.fetchall()]
            await con.commit()
            return cur.lastrowid

    async def upsert_user(self, u):
        await self.run("""INSERT INTO users(user_id,username,first_name,joined_at)
          VALUES(?,?,?,?) ON CONFLICT(user_id) DO UPDATE SET
          username=excluded.username,first_name=excluded.first_name""",
          (u.id,u.username,u.first_name,utcnow()))

    async def changed(self, sql, params=()):
        """One atomic compare-and-set; rowcount, unlike lastrowid, works for UPDATE."""
        async with aiosqlite.connect(self.path) as con:
            cur = await con.execute(sql, params)
            await con.commit()
            return cur.rowcount > 0

    async def set_offers(self, uid, enabled):
        # Consent and scheduling/cancellation commit together. No retroactive mass send.
        now = datetime.now(timezone.utc)
        async with aiosqlite.connect(self.path) as con:
            await con.execute("UPDATE users SET marketing_consent=? WHERE user_id=?", (int(enabled),uid))
            if not enabled:
                await con.execute("""UPDATE jobs SET status='cancelled' WHERE user_id=? 
                    AND kind IN ('join_offer_1','join_offer_2','discover') AND status='pending'""",(uid,))
            else:
                # Only cancelled, never-dispatched stages may be resumed by explicit re-opt-in.
                for kind, days in ((JOIN_OFFER_1,2),(JOIN_OFFER_2,7)):
                    await con.execute("""UPDATE jobs SET status='pending',due_at=? WHERE user_id=?
                        AND kind=? AND status='cancelled'""",
                        ((now+timedelta(days=days)).isoformat(),uid,kind))
                await con.execute("""INSERT OR IGNORE INTO jobs(user_id,kind,due_at,created_at)
                    SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM users WHERE user_id=? AND marketing_consent=1)""",
                    (uid,JOIN_OFFER_1,(now+timedelta(days=2)).isoformat(),now.isoformat(),uid))
                await con.execute("""INSERT OR IGNORE INTO jobs(user_id,kind,due_at,created_at)
                    SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM jobs WHERE user_id=?
                    AND kind='join_offer_1' AND status='sent')""",
                    (uid,JOIN_OFFER_2,(now+timedelta(days=7)).isoformat(),now.isoformat(),uid))
                # This chain replaces overlapping old promotional discovery reminders.
                await con.execute("UPDATE jobs SET status='skipped' WHERE user_id=? AND kind='discover' AND status='pending'",(uid,))
            await con.commit()

    async def finish_offer(self, job):
        # Date stage 2 from actual delivery of stage 1: no back-to-back offers after downtime.
        now = datetime.now(timezone.utc)
        async with aiosqlite.connect(self.path) as con:
            await con.execute("UPDATE jobs SET status='sent' WHERE id=? AND status IN ('dispatching','unknown')",(job["id"],))
            if job["kind"] == JOIN_OFFER_1:
                await con.execute("""INSERT OR IGNORE INTO jobs(user_id,kind,due_at,created_at)
                    SELECT ?,?,?,? WHERE EXISTS(SELECT 1 FROM users WHERE user_id=? AND marketing_consent=1)""",
                    (job["user_id"],JOIN_OFFER_2,(now+timedelta(days=7)).isoformat(),now.isoformat(),job["user_id"]))
            await con.commit()

    async def grant(self, uid, pid):
        await self.run("INSERT OR IGNORE INTO entitlements(user_id,product_id,acquired_at) VALUES(?,?,?)",
                       (uid,pid,utcnow()))

    async def schedule(self, uid, kind, minutes, payload=""):
        due=(datetime.now(timezone.utc)+timedelta(minutes=minutes)).isoformat()
        if kind == "discover":
            # Keep the older per-practice reminder for existing opt-ins only; playing
            # several audios shouldn't enqueue a pile of simultaneous promotions.
            await self.run("""INSERT INTO jobs(user_id,kind,payload,due_at,created_at)
                SELECT ?,'discover',?,?,? WHERE EXISTS(SELECT 1 FROM users WHERE user_id=? AND marketing_consent=1)
                AND NOT EXISTS(SELECT 1 FROM jobs WHERE user_id=? AND
                  (kind IN ('join_offer_1','join_offer_2') OR (kind='discover' AND status IN ('pending','dispatching'))))""",
                (uid,payload,due,utcnow(),uid,uid))
            return
        await self.run("INSERT INTO jobs(user_id,kind,payload,due_at,status,created_at) VALUES(?,?,?,?,?,?)",
                       (uid,kind,payload,due,"pending",utcnow()))

db = DB(DB_PATH)

async def send_practice(target, user, pid):
    item=FREE.get(pid)
    if not item:
        return
    image=item.get("image")
    image_path = get_media_path("images", image, f"бесплатная практика {pid}: изображение")
    if image_path:
        await target.answer_photo(FSInputFile(image_path))
    body=(f"<b>{item['title']}</b>\n\n{item['description']}\n\n"
          f"<b>Для чего:</b>\n{item['purpose']}\n\n"
          f"<b>Рекомендации:</b>\n{item['recommendations']}")
    await target.answer(body, reply_markup=bottom_menu())
    video=item.get("video")
    video_path = get_media_path("video", video, f"бесплатная практика {pid}: видео")
    if video_path:
        await target.answer_video(FSInputFile(video_path), caption=f"Видео: {item['title']}")
    audio=item.get("audio")
    audio_path = get_media_path("audio", audio, f"бесплатная практика {pid}: аудио")
    if audio_path:
        await target.answer_audio(FSInputFile(audio_path), caption=item["title"])
    elif audio:
        await target.answer("Аудиозапись пока не добавлена.")
    await db.run("""INSERT INTO pending_reflections(user_id,practice_id,created_at)
      VALUES(?,?,?) ON CONFLICT(user_id) DO UPDATE SET
      practice_id=excluded.practice_id,created_at=excluded.created_at""",(user.id,pid,utcnow()))
    await target.answer(item.get("closing") or "💗 После прослушивания побудь 1–2 минуты в тишине, а затем обязательно напиши рефлексию: что почувствовал(а), какие ощущения заметил(а) в теле и изменилось ли состояние.")
    await db.grant(user.id,pid)
    await db.schedule(user.id,"feedback",FEEDBACK_DELAY_MINUTES,pid)
    await db.schedule(user.id,"discover",3*24*60,pid)

bot_dp = Dispatcher()

def _ts():
    return int(datetime.now(timezone.utc).timestamp())


async def approve_pending_join(bot, channel_id, uid, requested_at):
    if not JOIN_REQUEST_CHANNEL_ID or channel_id != JOIN_REQUEST_CHANNEL_ID:
        return
    key = (channel_id, uid, requested_at)
    now = _ts()
    # A finite lease lets a restarted worker finish approval without repeating the DM.
    claimed = await db.changed("""UPDATE join_requests SET phase='approving', attempts=attempts+1,retry_at=?
        WHERE channel_id=? AND user_id=? AND requested_at=? AND phase IN ('pending','welcoming','approving')
        AND retry_at<=?""", (now+90,*key,now))
    if not claimed:
        return
    row = await db.run("SELECT attempts FROM join_requests WHERE channel_id=? AND user_id=? AND requested_at=?", key, one=True)
    if not row:
        return  # superseded by a more recent application
    attempt = row["attempts"]
    phase, delay = "approved", 0
    try:
        await bot.approve_chat_join_request(chat_id=channel_id, user_id=uid, request_timeout=15)
    except TelegramBadRequest as exc:
        # Telegram also returns these when the applicant withdrew or another admin
        # resolved the request. They need no retries and do not prove *our* approval.
        if any(s in str(exc.message).lower() for s in ("hide_requester_missing","user_already_participant","user already participant","join request not found")):
            phase = "resolved"
        else:
            phase = "failed"
    except TelegramForbiddenError:
        phase = "failed"  # admin permission is missing; retrying every poll will not fix this
    except TelegramRetryAfter as exc:
        phase, delay = "pending", int(exc.retry_after)+1
    except Exception as exc:
        phase, delay = "pending", min(30 * 2**min(attempt-1,4), 300)
        logging.warning("Не удалось подтвердить заявку (%s), попытка %s.", type(exc).__name__,attempt)
    if phase == "pending" and (attempt >= 5 or now + delay > requested_at + 1800):
        phase = "failed"
    if phase == "failed":
        logging.warning("Заявка не одобрена автоматически; проверьте доступ бота и заявки в канале.")
    await db.changed("""UPDATE join_requests SET phase=?,retry_at=? WHERE channel_id=? AND user_id=?
        AND requested_at=? AND phase='approving' AND attempts=?""", (phase, _ts()+delay, *key, attempt))


@bot_dp.chat_join_request()
async def channel_join_request(req: ChatJoinRequest, bot: Bot):
    if not JOIN_REQUEST_CHANNEL_ID or req.chat.id != JOIN_REQUEST_CHANNEL_ID or req.chat.type != "channel":
        return
    now, requested_at = _ts(), int(req.date.timestamp())
    key = (req.chat.id, req.from_user.id, requested_at)
    # A replay or a duplicate update can't DM a second time. A later genuine request
    # by the same person *can* be welcomed again, without resubscribing to offers.
    won = await db.changed("""INSERT INTO join_requests(channel_id,user_id,requested_at,phase,retry_at)
        VALUES(?,?,?,'welcoming',?) ON CONFLICT(channel_id,user_id) DO UPDATE SET
        requested_at=excluded.requested_at, phase='welcoming', retry_at=excluded.retry_at, attempts=0
        WHERE excluded.requested_at>join_requests.requested_at""", (*key,now+90))
    if not won:
        return
    # Telegram's temporary private chat is available for about five minutes and only
    # while the request is pending. Never send this first DM to from_user.id instead.
    if 0 <= now-requested_at < 300:
        try:
            me = await asyncio.wait_for(bot.me(), timeout=6)
            link = f"https://t.me/{me.username}?start=welcome" if me.username else None
        except Exception:
            link = None
        markup = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="Открыть практики",url=link)]]) if link else None
        try:
            await bot.send_message(req.user_chat_id,
                "💫 <b>Приветствую тебя!</b> 💫\n\n"
                "Это бот Анны Хатор. Твоя заявка на вступление в канал получена\n\n"
                "Приглашаю тебя в мир звуковых и сенсорных практик, где начинается путь к себе, внутренней гармонии и новому состоянию\n\n"
                + ("Если чувствуешь отклик, нажми кнопку ниже и начни знакомство с практиками 💛"
                   if link else "Если чувствуешь отклик, отправь сюда /start welcome и начни знакомство с практиками 💛"),
                reply_markup=markup,request_timeout=12)
        except Exception as exc:
            logging.info("Приветствие по заявке не доставлено (%s); одобрение продолжается.",type(exc).__name__)
    await db.changed("""UPDATE join_requests SET phase='pending',retry_at=0 WHERE channel_id=?
        AND user_id=? AND requested_at=? AND phase='welcoming'""",key)
    await approve_pending_join(bot,*key)


async def retry_join_approvals(bot):
    if not JOIN_REQUEST_CHANNEL_ID:
        return
    now = _ts()
    # Don't resolve an old/withdrawn request after long downtime on recycled user/chat IDs.
    await db.changed("""UPDATE join_requests SET phase='expired' WHERE channel_id=?
        AND requested_at<? AND phase IN ('pending','approving','welcoming') AND retry_at<=?""",
        (JOIN_REQUEST_CHANNEL_ID,now-1800,now))
    rows = await db.run("""SELECT channel_id,user_id,requested_at FROM join_requests WHERE channel_id=?
        AND phase IN ('pending','approving','welcoming') AND retry_at<=? ORDER BY retry_at LIMIT 20""",
        (JOIN_REQUEST_CHANNEL_ID,now),all_rows=True)
    for r in rows:
        await approve_pending_join(bot,r["channel_id"],r["user_id"],r["requested_at"])


def offers_menu(enabled):
    return kb([[("Бесплатные практики","free:list")],[("Платные продукты","paid:list")],
               [("Отключить предложения","join:offers:off") if enabled else ("Хочу получать предложения","join:offers:on")]])


@bot_dp.callback_query(F.data.in_({"join:offers:on","join:offers:off"}))
async def join_offers(c: CallbackQuery):
    if not c.message or c.message.chat.type != "private" or c.message.chat.id != c.from_user.id:
        await c.answer("Открой личный чат с ботом.",show_alert=True)
        return
    enabled = c.data == "join:offers:on"
    await db.upsert_user(c.from_user)
    await db.set_offers(c.from_user.id,enabled)
    await c.answer()
    await c.message.answer("Предложения включены. Отказаться можно в любой момент: /marketing_off."
        if enabled else "Предложения отключены. Практики по-прежнему доступны.",
        reply_markup=offers_menu(enabled))


@bot_dp.message(CommandStart())
async def start(m: Message):
    await db.upsert_user(m.from_user)
    arg=(m.text or "").partition(" ")[2].strip()
    await send_welcome(m)
    if arg == "welcome" and m.chat.type == "private":
        u=await db.run("SELECT marketing_consent FROM users WHERE user_id=?",(m.from_user.id,),one=True)
        await m.answer("С чего хочешь начать? Бесплатно доступны молитва-активация, «Расслабление» и «Погружение». "
            "В платном разделе есть «Заземление», личная сессия с Анной и капсула «Интуиция».\n\n"
            "Если включишь предложения, я пришлю две подборки: первую через два дня, вторую ещё через неделю. "
            "Они не обязательны: оба раздела уже открыты.",reply_markup=offers_menu(bool(u and u["marketing_consent"])))
    if arg in FREE:
        await send_practice(m,m.from_user,arg)

@bot_dp.message(F.text == "Главная")
async def bottom_home(m: Message):
    await send_welcome(m)

@bot_dp.message(F.text == "Бесплатные практики")
async def bottom_free(m: Message):
    await m.answer("Бесплатные практики:",reply_markup=free_menu())

@bot_dp.message(F.text == "Платные практики")
async def bottom_paid(m: Message):
    await m.answer("Платные продукты:",reply_markup=paid_menu())

@bot_dp.message(F.text == "Мои практики")
async def bottom_mine(m: Message):
    rows=await db.run("SELECT product_id FROM entitlements WHERE user_id=? ORDER BY acquired_at DESC",(m.from_user.id,),all_rows=True)
    names={**{k:v["title"] for k,v in FREE.items()},**{k:v["title"] for k,v in PAID.items()}}
    buttons=[[(("Повторить: "+names.get(r["product_id"],r["product_id"])),"again:"+r["product_id"])] for r in rows if r["product_id"] in FREE]
    buttons.append([("В главное меню","home")])
    await m.answer("Твои практики:" if rows else "Пока у тебя нет полученных практик. Начни с бесплатных 💫",reply_markup=kb(buttons) if rows else main_menu())

@bot_dp.message(F.text == "Ближайшие мероприятия")
async def bottom_event(m: Message):
    await send_event(m)


@bot_dp.message(F.text == "Обо мне")
async def bottom_about(m: Message):
    await send_about(m)

@bot_dp.message(F.text == "Связаться с Анной")
async def bottom_contact(m: Message):
    await m.answer(f"Связаться с Анной: {ANNA_LINK}",reply_markup=bottom_menu())


@bot_dp.message(F.text == "Поддержка")
async def bottom_support(m: Message):
    await db.run(
        "INSERT INTO pending_support(user_id,created_at) VALUES(?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET created_at=excluded.created_at",
        (m.from_user.id, utcnow()),
    )
    await m.answer(
        "Опиши, пожалуйста, что произошло. Например: не открывается практика или не приходит аудио. "
        "Я передам сообщение службе поддержки.",
        reply_markup=back_menu(),
    )

@bot_dp.message(Command("help"))
async def help_cmd(m: Message):
    await m.answer("Выбери раздел в меню ниже. Для связи с Анной нажми «Связаться с Анной».",reply_markup=main_menu())

@bot_dp.callback_query(F.data=="home")
async def home(c: CallbackQuery):
    await send_welcome(c.message)
    await c.answer()

@bot_dp.callback_query(F.data=="free:list")
async def free_list(c: CallbackQuery):
    await c.message.answer("Бесплатные практики:",reply_markup=free_menu()); await c.answer()

@bot_dp.callback_query(F.data.startswith("free:"))
async def free_item(c: CallbackQuery):
    await send_practice(c.message,c.from_user,c.data.split(":",1)[1]); await c.answer()

@bot_dp.callback_query(F.data=="paid:list")
async def paid_list(c: CallbackQuery):
    await c.message.answer("Платные продукты:",reply_markup=paid_menu()); await c.answer()

@bot_dp.callback_query(F.data.startswith("paid:"))
async def paid_item(c: CallbackQuery):
    pid=c.data.split(":",1)[1]
    item=PAID.get(pid)
    if not item:
        await c.answer(); return
    price=(f"\n\n<b>Стоимость: {item['price']:,} ₽</b>".replace(",", " ")
           if item.get("price") else "")
    image=item.get("image")
    image_path = get_media_path("images", image, f"платный продукт {pid}: изображение")
    if image_path:
        await c.message.answer_photo(FSInputFile(image_path))
    body=f"<b>{item['title']}</b>\n\n{item['description']}"
    if item.get("purpose"): body+=f"\n\n<b>Для чего:</b>\n{item['purpose']}"
    if item.get("includes"): body+=f"\n\n<b>Что входит:</b>\n{item['includes']}"
    if item.get("recommendations"): body+=f"\n\n<b>Рекомендации:</b>\n{item['recommendations']}"
    body+=price
    if pid in {"grounding", "session", "intuition_capsule"}:
        await c.message.answer(body,reply_markup=payment_menu(pid))
        # Материалы платного продукта отправляются только после подтверждения оплаты администратором.
    elif pid == "intuition_sound":
        await c.message.answer(
            "Звукокод «Интуиция» входит в арома-звуковую капсулу и отдельно пока не продаётся.",
            reply_markup=paid_menu()
        )
    else:
        await c.message.answer(body+"\n\nДля записи или заказа напиши Анне в личные сообщения.",reply_markup=order_menu(pid))
    await c.answer()

@bot_dp.callback_query(F.data.startswith("order:"))
async def order(c: CallbackQuery):
    pid=c.data.split(":",1)[1]
    title=PAID.get(pid,{}).get("title","продукт")
    await c.message.answer(f"Чтобы оформить запись или заказ «{title}», напиши Анне: {ANNA_LINK}",reply_markup=back_menu())
    await c.answer()

@bot_dp.callback_query(F.data.startswith("pay:details"))
async def pay_details(c: CallbackQuery):
    parts = c.data.split(":")
    pid = parts[2] if len(parts) > 2 else "grounding"
    item = PAID.get(pid)
    if not item or not item.get("price"):
        await c.answer("Не удалось определить продукт", show_alert=True)
        return
    if yk_api_enabled():
        await c.answer()
        if YOOKASSA_SEND_RECEIPT:
            WAITING_EMAIL[c.from_user.id] = pid
            await c.message.answer("Напиши свой e-mail: на него придёт чек.")
        else:
            await send_payment_link(c.bot, c.from_user.id, pid)
        return
    if yk_enabled():
        info = INVOICE_INFO.get(pid, (item["title"][:32], item["title"][:255]))
        provider_data = None
        if YOOKASSA_SEND_RECEIPT:
            provider_data = json.dumps({"receipt": {
                "items": [{
                    "description": item["title"][:128],
                    "quantity": "1.00",
                    "amount": {"value": f"{item['price']:.2f}", "currency": "RUB"},
                    "vat_code": YOOKASSA_VAT_CODE,
                    "payment_mode": "full_payment",
                    "payment_subject": "service",
                }],
                "tax_system_code": YOOKASSA_TAX_SYSTEM_CODE,
            }}, ensure_ascii=False)
        try:
            await c.bot.send_invoice(
                chat_id=c.from_user.id,
                title=info[0],
                description=info[1],
                payload=f"yk:{pid}",
                provider_token=YOOKASSA_PROVIDER_TOKEN,
                currency="RUB",
                prices=[LabeledPrice(label=info[0], amount=int(item["price"]) * 100)],
                need_email=YOOKASSA_SEND_RECEIPT,
                send_email_to_provider=YOOKASSA_SEND_RECEIPT,
                provider_data=provider_data,
            )
        except Exception:
            logging.exception("Не удалось выставить счёт ЮKassa")
            await c.message.answer("Не удалось открыть оплату. Попробуй ещё раз позже или напиши Анне: " + ANNA_LINK)
        await c.answer()
        return
    await c.message.answer(
        f"Реквизиты для оплаты «{item['title']}»\n\n"
        + PAYMENT_DETAILS
        + "\n\nПосле перевода нажми «Я оплатил(а)». Анна проверит оплату вручную.",
        reply_markup=payment_menu(pid)
    )
    await c.answer()


async def send_payment_link(bot: Bot, user_id: int, pid: str, email: str | None = None):
    item = PAID[pid]
    amount = {"value": f"{item['price']:.2f}", "currency": "RUB"}
    title = INVOICE_INFO.get(pid, (item["title"],))[0]
    try:
        me = await bot.me()
        body = {
            "amount": amount,
            "capture": True,
            "confirmation": {"type": "redirect", "return_url": f"https://t.me/{me.username}"},
            "description": f"{title}, Telegram ID {user_id}"[:128],
            "metadata": {"user_id": str(user_id), "product_id": pid},
        }
        if email:
            body["receipt"] = {
                "customer": {"email": email},
                "items": [{
                    "description": item["title"][:128], "quantity": "1.00", "amount": amount,
                    "vat_code": YOOKASSA_VAT_CODE, "payment_mode": "full_payment",
                    "payment_subject": "service",
                }],
                "tax_system_code": YOOKASSA_TAX_SYSTEM_CODE,
            }
        payment = await yk_request("POST", YOOKASSA_API, json=body,
                                   headers={"Idempotence-Key": str(uuid.uuid4())})
        await db.run(
            "INSERT INTO yk_orders(payment_id,user_id,product_id,amount,created_at) VALUES(?,?,?,?,?)",
            (payment["id"], user_id, pid, item["price"], utcnow()))
        url = payment["confirmation"]["confirmation_url"]
    except Exception:
        logging.exception("Не удалось создать платёж ЮKassa")
        await bot.send_message(user_id, "Не удалось открыть оплату. Попробуй позже или напиши Анне: " + ANNA_LINK)
        return
    await bot.send_message(
        user_id,
        f"«{item['title']}» — {item['price']} ₽\n\nПосле оплаты бот сам пришлёт доступ.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Перейти к оплате", url=url)],
            [InlineKeyboardButton(text="Проверить оплату", callback_data=f"ykcheck:{payment['id']}")],
        ]))


async def process_order(bot: Bot, order: dict) -> str:
    """Проверяет платёж в ЮKassa и один раз выдаёт продукт. Возвращает статус."""
    payment_id = order["payment_id"]
    payment = await yk_request("GET", f"{YOOKASSA_API}/{payment_id}")
    status = payment.get("status", "pending")
    if status == "canceled":
        await db.run("UPDATE yk_orders SET status='canceled' WHERE payment_id=? AND status='pending'", (payment_id,))
        return status
    if status != "succeeded":
        return status
    # Атомарно забираем заказ, чтобы кнопка и фоновая проверка не выдали его дважды.
    async with aiosqlite.connect(db.path) as con:
        cur = await con.execute(
            "UPDATE yk_orders SET status='succeeded' WHERE payment_id=? AND status='pending'", (payment_id,))
        await con.commit()
        if cur.rowcount != 1:
            return status
    uid, pid, amount = order["user_id"], order["product_id"], order["amount"]
    title = PAID[pid]["title"]
    await db.grant(uid, pid)
    await db.run(
        "INSERT OR IGNORE INTO yookassa_payments(user_id,product_id,amount,telegram_charge_id,provider_charge_id,created_at) VALUES(?,?,?,?,?,?)",
        (uid, pid, amount, f"api:{payment_id}", payment_id, utcnow()))
    await db.run(
        "INSERT INTO payment_requests(user_id,product_id,amount,status,created_at,reviewed_at,reviewed_by) VALUES(?,?,?,'approved',?,?,0)",
        (uid, pid, amount, utcnow(), utcnow()))
    delivered = True
    try:
        await bot.send_message(uid, f"Оплата получена 💛 «{title}» — {amount} ₽.")
        await deliver_product(bot, uid, pid)
    except Exception:
        delivered = False
        logging.exception("Не удалось выдать продукт после оплаты %s", payment_id)
    if ADMIN_ID:
        try:
            note = "" if delivered else "\n⚠️ Автоматическая выдача не удалась, отправьте вручную."
            await bot.send_message(
                ADMIN_ID,
                f"💰 Оплата через ЮKassa\n{title} — {amount} ₽\nTelegram ID: {uid}\nID платежа: {payment_id}{note}")
        except Exception:
            logging.exception("Не удалось уведомить администратора об оплате")
    return status


async def yk_poll_loop(bot: Bot):
    while True:
        try:
            since = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
            orders = await db.run(
                "SELECT * FROM yk_orders WHERE status='pending' AND created_at>=?", (since,), all_rows=True)
            for order in orders:
                try:
                    await process_order(bot, order)
                except Exception:
                    logging.exception("Ошибка проверки платежа %s", order["payment_id"])
        except Exception:
            logging.exception("Ошибка фоновой проверки платежей")
        await asyncio.sleep(YOOKASSA_POLL_SECONDS)


@bot_dp.callback_query(F.data.startswith("ykcheck:"))
async def yk_check(c: CallbackQuery):
    order = await db.run("SELECT * FROM yk_orders WHERE payment_id=? AND user_id=?",
                         (c.data.split(":", 1)[1], c.from_user.id), one=True)
    if not order:
        await c.answer("Заказ не найден. Напиши Анне.", show_alert=True)
        return
    try:
        status = await process_order(c.bot, order)
    except Exception:
        logging.exception("Ошибка проверки платежа")
        await c.answer("Не получилось проверить. Попробуй через минуту.", show_alert=True)
        return
    texts = {"succeeded": "Оплата прошла, доступ отправлен в чат.",
             "canceled": "Платёж отменён. Можно оформить оплату заново."}
    await c.answer(texts.get(status, "Оплата пока не поступила."), show_alert=True)


@bot_dp.message(F.text & ~F.text.startswith("/"), lambda m: m.from_user.id in WAITING_EMAIL)
async def yk_receipt_email(m: Message):
    email = m.text.strip()
    if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email):
        WAITING_EMAIL.pop(m.from_user.id, None)
        await m.answer("Это не похоже на e-mail. Нажми «Оплатить» ещё раз.")
        return
    await send_payment_link(m.bot, m.from_user.id, WAITING_EMAIL.pop(m.from_user.id), email)


async def deliver_product(bot: Bot, user_id: int, pid: str):
    """Выдача доступа после подтверждённой оплаты (ручной или через ЮKassa)."""
    product = PAID[pid]
    await db.grant(user_id, pid)
    if pid in {"grounding", "intuition_capsule"}:
        audio_path = get_media_path("audio", product.get("audio"), f"подтвержденная покупка {pid}")
        if audio_path:
            await bot.send_audio(user_id, FSInputFile(audio_path), caption=product["title"])
        else:
            await bot.send_message(user_id, "Аудиофайл пока не загружен в бота. Анна отправит его отдельно.")
        if pid == "intuition_capsule":
            await bot.send_message(
                user_id,
                "Арома-масло будет отправлено по почте. По вопросам доставки напиши Анне: " + ANNA_LINK
            )
    elif pid == "session":
        await bot.send_message(
            user_id,
            "Анна свяжется с тобой для записи на онлайн-сессию. Если хочешь написать первой: " + ANNA_LINK
        )


@bot_dp.pre_checkout_query()
async def yk_pre_checkout(q: PreCheckoutQuery):
    pid = (q.invoice_payload or "").split(":", 1)[-1]
    item = PAID.get(pid)
    if not (q.invoice_payload or "").startswith("yk:") or not item or not item.get("price") \
            or q.currency != "RUB" or q.total_amount != int(item["price"]) * 100:
        await q.answer(ok=False, error_message="Не удалось проверить заказ. Попробуй ещё раз или напиши Анне.")
        return
    await q.answer(ok=True)


@bot_dp.message(F.successful_payment)
async def yk_successful_payment(m: Message):
    sp = m.successful_payment
    pid = (sp.invoice_payload or "").split(":", 1)[-1]
    item = PAID.get(pid)
    if not item:
        logging.error("Оплата с неизвестным payload: %s", sp.invoice_payload)
        if ADMIN_ID:
            await m.bot.send_message(ADMIN_ID, f"⚠️ Пришла оплата с неизвестным товаром: {sp.invoice_payload}, {sp.total_amount/100:.0f} ₽, пользователь {m.from_user.id}")
        return
    amount = sp.total_amount // 100
    already = await db.run("SELECT id FROM yookassa_payments WHERE telegram_charge_id=?",
                           (sp.telegram_payment_charge_id,), one=True)
    if already:
        return
    await db.run(
        "INSERT INTO yookassa_payments(user_id,product_id,amount,telegram_charge_id,provider_charge_id,created_at) VALUES(?,?,?,?,?,?)",
        (m.from_user.id, pid, amount, sp.telegram_payment_charge_id, sp.provider_payment_charge_id, utcnow())
    )
    await db.run(
        "INSERT INTO payment_requests(user_id,product_id,amount,status,created_at,reviewed_at,reviewed_by) VALUES(?,?,?,'approved',?,?,0)",
        (m.from_user.id, pid, amount, utcnow(), utcnow())
    )
    await m.answer(f"Оплата получена 💛 «{item['title']}» — {amount:,} ₽.".replace(",", " "))
    try:
        await deliver_product(m.bot, m.from_user.id, pid)
    except Exception:
        logging.exception("Не удалось выдать продукт после оплаты")
        await m.answer("Оплата прошла, но доступ выдать автоматически не удалось. Анна свяжется с тобой: " + ANNA_LINK)
    if ADMIN_ID:
        try:
            await m.bot.send_message(
                ADMIN_ID,
                f"💰 Оплата через ЮKassa\nПродукт: {item['title']} — {amount} ₽\n"
                f"Клиент: {m.from_user.full_name} (@{m.from_user.username or 'нет'}, id {m.from_user.id})\n"
                f"ID платежа: {sp.provider_payment_charge_id}"
            )
        except Exception:
            logging.exception("Не удалось уведомить администратора об оплате")


@bot_dp.callback_query(F.data.startswith("pay:claim"))
async def pay_claim(c: CallbackQuery):
    parts = c.data.split(":")
    pid = parts[2] if len(parts) > 2 else "grounding"
    item = PAID.get(pid)
    if not item or not item.get("price"):
        await c.answer("Не удалось определить продукт", show_alert=True)
        return
    amount = item["price"]
    existing = await db.run(
        "SELECT id FROM payment_requests WHERE user_id=? AND product_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
        (c.from_user.id, pid), one=True
    )
    req_id = existing["id"] if existing else await db.run(
        "INSERT INTO payment_requests(user_id,product_id,amount,status,created_at) VALUES(?,?,?,'pending',?)",
        (c.from_user.id, pid, amount, utcnow())
    )
    await c.message.answer(
        f"Заявка на проверку оплаты «{item['title']}» отправлена Анне. После подтверждения бот пришлёт доступ.",
        reply_markup=back_menu()
    )
    if ADMIN_ID and not existing:
        try:
            await c.bot.send_message(
                ADMIN_ID,
                f"Новая заявка #{req_id}\nПользователь: {c.from_user.full_name} (@{c.from_user.username or 'нет'})"
                f"\nПродукт: {item['title']} — {amount} ₽",
                reply_markup=admin_payment_menu(req_id)
            )
        except Exception:
            logging.exception("Не удалось уведомить администратора")
    await c.answer("Заявка создана")


@bot_dp.callback_query(F.data.startswith("admin:"))
async def admin_review(c: CallbackQuery):
    if not ADMIN_ID or c.from_user.id!=ADMIN_ID:
        await c.answer("Нет доступа",show_alert=True); return
    _,action,raw=c.data.split(":")
    req=await db.run("SELECT * FROM payment_requests WHERE id=? AND status='pending'",(int(raw),),one=True)
    if not req:
        await c.answer("Заявка уже обработана",show_alert=True); return
    status="approved" if action=="approve" else "rejected"
    await db.run("UPDATE payment_requests SET status=?,reviewed_at=?,reviewed_by=? WHERE id=?",(status,utcnow(),c.from_user.id,req["id"]))
    if status=="approved":
        await c.bot.send_message(
            req["user_id"],
            f"Оплата подтверждена 💛 Доступ к продукту «{PAID[req['product_id']]['title']}» открыт."
        )
        await deliver_product(c.bot, req["user_id"], req["product_id"])
        await c.message.edit_text(f"Заявка #{req['id']}: оплата подтверждена.")
    else:
        await c.bot.send_message(req["user_id"],"Не удалось подтвердить оплату. Пожалуйста, свяжись с Анной для уточнения.")
        await c.message.edit_text(f"Заявка #{req['id']}: отклонена.")
    await c.answer()

@bot_dp.callback_query(F.data=="event")
async def event_callback(c: CallbackQuery):
    await send_event(c.message)
    await c.answer()


@bot_dp.callback_query(F.data=="about")
async def about(c: CallbackQuery):
    await send_about(c.message)
    await c.answer()

@bot_dp.callback_query(F.data=="contact")
async def contact(c: CallbackQuery):
    await c.message.answer(f"Связаться с Анной: {ANNA_LINK}",reply_markup=back_menu()); await c.answer()


@bot_dp.callback_query(F.data == "support")
async def support_callback(c: CallbackQuery):
    await db.run(
        "INSERT INTO pending_support(user_id,created_at) VALUES(?,?) "
        "ON CONFLICT(user_id) DO UPDATE SET created_at=excluded.created_at",
        (c.from_user.id, utcnow()),
    )
    await c.message.answer(
        "Опиши, пожалуйста, что произошло. Например: не открывается практика или не приходит аудио. "
        "Я передам сообщение службе поддержки.",
        reply_markup=back_menu(),
    )
    await c.answer()

@bot_dp.callback_query(F.data=="mine")
async def mine(c: CallbackQuery):
    rows=await db.run("SELECT product_id,acquired_at FROM entitlements WHERE user_id=? ORDER BY acquired_at DESC",(c.from_user.id,),all_rows=True)
    names={**{k:v["title"] for k,v in FREE.items()},**{k:v["title"] for k,v in PAID.items()}}
    if not rows:
        await c.message.answer("Пока у тебя нет полученных практик. Начни с бесплатных 💫",reply_markup=main_menu())
    else:
        buttons=[]
        for r in rows:
            pid=r["product_id"]
            if pid in FREE: buttons.append([(f"Повторить: {names.get(pid,pid)}",f"again:{pid}")])
        buttons.append([("В главное меню","home")])
        await c.message.answer("Твои бесплатные практики:",reply_markup=kb(buttons))
    await c.answer()

@bot_dp.callback_query(F.data.startswith("again:"))
async def again(c: CallbackQuery):
    pid=c.data.split(":",1)[1]
    if pid in FREE: await send_practice(c.message,c.from_user,pid)
    else: await c.answer("Эта практика пока недоступна для повторной отправки.",show_alert=True); return
    await c.answer()

@bot_dp.callback_query(F.data=="settings")
async def settings(c: CallbackQuery):
    row=await db.run("SELECT reminders_enabled,marketing_consent FROM users WHERE user_id=?",(c.from_user.id,),one=True)
    if not row:
        await db.upsert_user(c.from_user); row={"reminders_enabled":1,"marketing_consent":0}
    await c.message.answer(
        "Настройки:\n"
        f"Напоминания: {'включены' if row['reminders_enabled'] else 'выключены'}\n"
        f"Новости и предложения: {'включены' if row['marketing_consent'] else 'выключены'}\n\n"
        "Команды:\n/reminders_on — включить напоминания\n/reminders_off — выключить\n/marketing_on — согласиться на новости\n/marketing_off — отказаться.",
        reply_markup=back_menu())
    await c.answer()

@bot_dp.message(F.text.in_({"/reminders_on","/reminders_off","/marketing_on","/marketing_off"}))
async def preferences(m: Message):
    mapping={"/reminders_on":("reminders_enabled",1,"Напоминания включены."),
             "/reminders_off":("reminders_enabled",0,"Напоминания выключены."),
             "/marketing_on":("marketing_consent",1,"Новости включены."),
             "/marketing_off":("marketing_consent",0,"Новости отключены.")}
    col,val,reply=mapping[m.text]
    if col == "marketing_consent" and m.chat.type != "private":
        await m.answer("Настроить предложения можно в личном чате с ботом.")
        return
    await db.upsert_user(m.from_user)
    if col == "marketing_consent":
        await db.set_offers(m.from_user.id, bool(val))
    else:
        await db.run(f"UPDATE users SET {col}=? WHERE user_id=?",(val,m.from_user.id))
    await m.answer(reply,reply_markup=main_menu())

@bot_dp.message(Command("admin"))
async def admin_panel(m: Message):
    if not ADMIN_ID or m.from_user.id!=ADMIN_ID: return
    users=await db.run("SELECT COUNT(*) n FROM users",one=True)
    pending=await db.run("SELECT COUNT(*) n FROM payment_requests WHERE status='pending'",one=True)
    feedback=await db.run("SELECT COUNT(*) n FROM feedback",one=True)
    consent=await db.run("SELECT COUNT(*) n FROM users WHERE marketing_consent=1",one=True)
    await m.answer(f"<b>Панель администратора</b>\nПользователей: {users['n']}\nСогласились на новости: {consent['n']}\nЗаявок ожидают: {pending['n']}\nОтветов на практики: {feedback['n']}\n\nКоманды: /payments, /users, /feedback, /broadcast Текст, /welcome_broadcast, /event_set Текст, /event_show, /event_clear, /event_send")

@bot_dp.message(Command("payments"))
async def payments(m: Message):
    if not ADMIN_ID or m.from_user.id!=ADMIN_ID: return
    rows=await db.run("SELECT * FROM payment_requests ORDER BY id DESC LIMIT 20",all_rows=True)
    await m.answer("\n".join(f"#{r['id']} user={r['user_id']} {r['product_id']} {r['amount']} ₽ — {r['status']}" for r in rows) or "Заявок пока нет.")

@bot_dp.message(Command("users"))
async def users(m: Message):
    if not ADMIN_ID or m.from_user.id!=ADMIN_ID: return
    rows=await db.run("SELECT user_id,username,first_name,joined_at FROM users ORDER BY joined_at DESC LIMIT 50",all_rows=True)
    await m.answer("Последние пользователи:\n"+("\n".join(f"{r['user_id']} @{r['username'] or '-'} {r['first_name'] or ''}" for r in rows) or "Пока нет."))

@bot_dp.message(Command("feedback"))
async def feedback_admin(m: Message):
    if not ADMIN_ID or m.from_user.id!=ADMIN_ID: return
    rows=await db.run("SELECT * FROM feedback ORDER BY id DESC LIMIT 30",all_rows=True)
    await m.answer("\n".join(f"#{r['id']} user {r['user_id']} [{r['practice_id']}]: {r['answer']} {r['details'] or ''}" for r in rows) or "Ответов пока нет.")

async def send_marketing_broadcast(bot: Bot, body: str):
    recipients = await db.run(
        "SELECT user_id FROM users WHERE marketing_consent=1",
        all_rows=True
    )
    sent = 0
    failed = 0
    for row in recipients:
        try:
            await bot.send_message(row["user_id"], body)
            sent += 1
            await asyncio.sleep(0.04)
        except Exception:
            failed += 1
            logging.exception("Ошибка рассылки пользователю %s", row["user_id"])
    return sent, failed, len(recipients)


@bot_dp.message(Command("event_set"))
async def event_set(m: Message):
    if not ADMIN_ID or m.from_user.id != ADMIN_ID:
        return
    body = (m.text or "").partition(" ")[2].strip()
    if not body:
        await m.answer("Формат: /event_set Текст мероприятия")
        return
    await db.run(
        "INSERT INTO bot_content(content_key,content_value,updated_at) VALUES('upcoming_event',?,?) "
        "ON CONFLICT(content_key) DO UPDATE SET content_value=excluded.content_value,updated_at=excluded.updated_at",
        (body, utcnow())
    )
    await m.answer("Описание ближайшего мероприятия сохранено. Оно появится в разделе «Ближайшее мероприятие».")


@bot_dp.message(Command("event_show"))
async def event_show(m: Message):
    if not ADMIN_ID or m.from_user.id != ADMIN_ID:
        return
    body = await get_event_text()
    await m.answer("<b>Текущее мероприятие:</b>\n\n" + (html.escape(body) if body else "Пока не задано."))


@bot_dp.message(Command("event_clear"))
async def event_clear(m: Message):
    if not ADMIN_ID or m.from_user.id != ADMIN_ID:
        return
    await db.run("DELETE FROM bot_content WHERE content_key='upcoming_event'")
    await m.answer("Информация о мероприятии удалена.")


@bot_dp.message(Command("event_send"))
async def event_send(m: Message):
    if not ADMIN_ID or m.from_user.id != ADMIN_ID:
        return
    body = await get_event_text()
    if not body:
        await m.answer("Сначала добавь мероприятие командой /event_set Текст")
        return
    sent, failed, total = await send_marketing_broadcast(
        m.bot, "<b>Ближайшее мероприятие</b>\n\n" + html.escape(body)
    )
    await m.answer(
        f"Рассылка мероприятия завершена. Отправлено: {sent}, ошибок: {failed}, "
        f"получателей с согласием: {total}."
    )


@bot_dp.message(Command("welcome_broadcast"))
async def welcome_broadcast(m: Message):
    if not ADMIN_ID or m.from_user.id != ADMIN_ID:
        return
    catalog = (
        "\n\n<b>Практики и продукты:</b>\n"
        "• Бесплатные практики: Молитва-активация, Звукокод заземления, Погружение\n"
        "• Звукокод «Заземление» — 888 ₽\n"
        "• Онлайн-сессия + персональный звукокод — 15 000 ₽\n"
        "• Арома-звуковая капсула «Интуиция» — 4 800 ₽"
    )
    body = "<b>Обновление от Анны Хатор 💫</b>\n\n" + WELCOME + catalog
    sent, failed, total = await send_marketing_broadcast(m.bot, body)
    await m.answer(
        f"Обновлённое приветствие отправлено. Отправлено: {sent}, ошибок: {failed}, "
        f"получателей с согласием: {total}."
    )


@bot_dp.message(Command("broadcast"))
async def broadcast(m: Message):
    if not ADMIN_ID or m.from_user.id!=ADMIN_ID: return
    body=(m.text or "").partition(" ")[2].strip()
    if not body:
        await m.answer("Формат: /broadcast Текст сообщения"); return
    sent, failed, total = await send_marketing_broadcast(m.bot, body)
    await m.answer(
        f"Рассылка завершена: отправлено {sent}, ошибок: {failed}, "
        f"получателей с согласием: {total}."
    )

@bot_dp.message(F.text & ~F.text.startswith("/"))
async def capture_support_or_reflection(m: Message):
    text = (m.text or "").strip()
    menu_labels = {
        "Главная", "Бесплатные практики", "Платные практики",
        "Мои практики", "Обо мне", "Связаться с Анной", "Поддержка",
        "Ближайшие мероприятия"
    }
    if text in menu_labels:
        return

    # First, check whether this user is writing to support.
    support_pending = await db.run(
        "SELECT user_id FROM pending_support WHERE user_id=?",
        (m.from_user.id,), one=True,
    )
    if support_pending:
        await db.run("DELETE FROM pending_support WHERE user_id=?", (m.from_user.id,))
        if not SUPPORT_ADMIN_IDS:
            await m.answer(
                "Сейчас служба поддержки ещё не настроена. Пожалуйста, напиши Анне: " + ANNA_LINK
            )
            return
        username = f"@{m.from_user.username}" if m.from_user.username else "не указан"
        sent = 0
        for admin_id in SUPPORT_ADMIN_IDS:
            try:
                await m.bot.send_message(
                    admin_id,
                    "🆘 <b>Новое обращение в поддержку</b>\n"
                    f"Пользователь: {m.from_user.full_name}\n"
                    f"Username: {username}\n"
                    f"Telegram ID: <code>{m.from_user.id}</code>\n\n"
                    f"Сообщение:\n{text}",
                    reply_markup=kb([[('Ответить пользователю', f'support:reply:{m.from_user.id}')]]),
                )
                sent += 1
            except Exception:
                logging.exception("Не удалось отправить обращение администратору %s", admin_id)
        if sent:
            await m.answer("Спасибо! Обращение передано в поддержку. Мы ответим тебе здесь 💛")
        else:
            await m.answer("Не удалось передать обращение. Пожалуйста, напиши Анне: " + ANNA_LINK)
        return

    # Admin reply mode: the admin pressed the reply button and is now typing a response.
    reply_target = await db.run(
        "SELECT user_id FROM support_reply_targets WHERE admin_id=?",
        (m.from_user.id,), one=True,
    )
    if reply_target:
        try:
            await m.bot.send_message(
                reply_target["user_id"],
                "💬 <b>Ответ службы поддержки:</b>\n\n" + text,
            )
            await db.run("DELETE FROM support_reply_targets WHERE admin_id=?", (m.from_user.id,))
            await m.answer("Ответ отправлен пользователю.")
        except Exception:
            logging.exception("Не удалось отправить ответ службы поддержки")
            await m.answer("Не удалось отправить ответ. Проверь, может ли пользователь получать сообщения от бота.")
        return

    pending=await db.run("SELECT practice_id FROM pending_reflections WHERE user_id=?",(m.from_user.id,),one=True)
    if not pending:
        return
    await db.run("INSERT INTO feedback(user_id,practice_id,answer,details,created_at) VALUES(?,?,?,?,?)",
                 (m.from_user.id,pending["practice_id"],"written_reflection",text,utcnow()))
    await db.run("DELETE FROM pending_reflections WHERE user_id=?",(m.from_user.id,))
    await m.answer(
        "Спасибо за твою рефлексию 💗 Она сохранена. Бережно наблюдай за своими ощущениями.",
        reply_markup=feedback_next_steps()
    )


@bot_dp.callback_query(F.data.startswith("support:reply:"))
async def support_reply_start(c: CallbackQuery):
    if c.from_user.id not in SUPPORT_ADMIN_IDS:
        await c.answer("Нет доступа", show_alert=True)
        return
    try:
        user_id = int(c.data.rsplit(":", 1)[1])
    except (ValueError, IndexError):
        await c.answer("Некорректный пользователь", show_alert=True)
        return
    await db.run(
        "INSERT INTO support_reply_targets(admin_id,user_id,created_at) VALUES(?,?,?) "
        "ON CONFLICT(admin_id) DO UPDATE SET user_id=excluded.user_id,created_at=excluded.created_at",
        (c.from_user.id, user_id, utcnow()),
    )
    await c.message.answer(f"Напиши следующим сообщением ответ пользователю <code>{user_id}</code>.")
    await c.answer()

@bot_dp.callback_query(F.data.startswith("fb:"))
async def feedback_choice(c: CallbackQuery):
    answer=c.data.split(":",1)[1]
    pending = await db.run("SELECT practice_id FROM pending_reflections WHERE user_id=?", (c.from_user.id,), one=True)
    practice_id = pending["practice_id"] if pending else "recent"
    await db.run("INSERT INTO feedback(user_id,practice_id,answer,created_at) VALUES(?,?,?,?)",
                 (c.from_user.id,practice_id,answer,utcnow()))
    await db.run("DELETE FROM pending_reflections WHERE user_id=?", (c.from_user.id,))
    await c.message.answer(
        "Спасибо за обратную связь 💛\n\n"
        "Если захочешь продолжить знакомство с практиками, выбери следующий шаг:",
        reply_markup=feedback_next_steps()
    )
    await c.answer("Ответ сохранён")

async def process_due_jobs(bot: Bot):
    jobs=await db.run("SELECT * FROM jobs WHERE status='pending' AND due_at<=? ORDER BY due_at,id LIMIT 50",(utcnow(),),all_rows=True)
    for job in jobs:
        jid,uid,kind=job["id"],job["user_id"],job["kind"]
        promotion=kind in (JOIN_OFFER_1,JOIN_OFFER_2,"discover")
        if promotion:
            # One atomic claim includes a *current* opt-in; pending jobs alone are never consent.
            # Ambiguous transport errors are terminal to avoid sending the same offer twice.
            claimed=await db.changed("""UPDATE jobs SET status='dispatching' WHERE id=? AND status='pending'
                AND EXISTS(SELECT 1 FROM users WHERE user_id=? AND marketing_consent=1 AND reminders_enabled=1)
                AND (kind!='discover' OR NOT EXISTS(SELECT 1 FROM jobs AS other WHERE other.user_id=?
                    AND (other.kind IN ('join_offer_1','join_offer_2') OR (other.kind='discover'
                        AND other.status IN ('dispatching','sent','unknown') AND other.due_at>=?))))""",
                (jid,uid,uid,(datetime.now(timezone.utc)-timedelta(days=7)).isoformat()))
            if not claimed:
                await db.changed("UPDATE jobs SET status='skipped' WHERE id=? AND status='pending'",(jid,))
                continue
            if kind==JOIN_OFFER_1:
                text="Удалось попробовать первую практику? Если хочешь ещё одну, начни с «Расслабления» или выбери другую бесплатно."
                markup=kb([[("Посмотреть «Расслабление»","free:relaxation")],[("Все бесплатные практики","free:list")],
                           [("Отключить предложения","join:offers:off")]])
            elif kind==JOIN_OFFER_2:
                text="Если захочешь продолжить, у Анны есть «Заземление», личная сессия и капсула «Интуиция». Описание и цены в каталоге. Это последняя подборка."
                markup=offers_menu(True)
            else:
                text="Если захочется продолжить знакомство со звучанием, загляни в другие практики и продукты 💫"
                markup=offers_menu(True)
            try:
                await bot.send_message(uid,text,reply_markup=markup)
            except TelegramRetryAfter as exc:
                # A 429 explicitly rejected the send, so retrying it is safe.
                due=(datetime.now(timezone.utc)+timedelta(seconds=max(1,int(exc.retry_after))+1)).isoformat()
                await db.changed("""UPDATE jobs SET status='pending',due_at=? WHERE id=? AND status='dispatching'
                    AND EXISTS(SELECT 1 FROM users WHERE user_id=? AND marketing_consent=1)""",(due,jid,uid))
            except Exception as exc:
                await db.changed("UPDATE jobs SET status='unknown' WHERE id=? AND status='dispatching'",(jid,))
                logging.warning("Предложение не повторяется после неопределённой доставки (%s).",type(exc).__name__)
            else:
                # If local persistence fails *after* Telegram sends, the dispatch claim
                # remains terminal; do not convert it to pending.
                await db.finish_offer(job)
            continue
        if not await db.changed("UPDATE jobs SET status='processing' WHERE id=? AND status='pending'",(jid,)):
            continue
        user=await db.run("SELECT reminders_enabled FROM users WHERE user_id=?",(uid,),one=True)
        if not user or not user["reminders_enabled"]:
            await db.run("UPDATE jobs SET status='skipped' WHERE id=?",(jid,)); continue
        try:
            if kind=="feedback":
                await bot.send_message(uid,"Как тебе практика? Поделись, что ты заметил(а) после прослушивания.",reply_markup=feedback_menu())
            await db.run("UPDATE jobs SET status='sent' WHERE id=?",(jid,))
        except TelegramForbiddenError:
            await db.run("UPDATE jobs SET status='skipped' WHERE id=?",(jid,))
        except Exception:
            logging.exception("Ошибка отправки напоминания")
            await db.run("UPDATE jobs SET status='pending' WHERE id=?",(jid,))


async def reminder_loop(bot: Bot):
    while True:
        try:
            await retry_join_approvals(bot)
            await process_due_jobs(bot)
        except Exception:
            logging.exception("Ошибка фоновой обработки")
        await asyncio.sleep(REMINDER_POLL_SECONDS)

async def health(_request):
    return web.json_response({"status":"ok","service":"mirpraktikbot"})

async def run_http():
    app=web.Application()
    app.router.add_get("/",health)
    app.router.add_get("/health",health)
    runner=web.AppRunner(app)
    await runner.setup()
    site=web.TCPSite(runner,"0.0.0.0",PORT)
    await site.start()
    logging.info("HTTP health server listening on 0.0.0.0:%s",PORT)
    return runner

def audit_media():
    expected = {
        "images": [
            "welcome.png", "grounding.png", "intuition_capsule.png",
            "intuition_sound.png", "pogruzhenie.png", "relaxation.png",
            "session.png",
        ],
        "audio": [
            "activation.m4a", "grounding.mp3", "pogruzhenie.mp3",
            "relaxation.mp3", "intuition_sound.mp3",
        ],
        "video": [
            "about.me.mp4", "molitva.mp4", "pogruzhenie.mp4",
            "relaxation.mp4",
        ],
    }
    for folder, filenames in expected.items():
        for filename in filenames:
            path = BASE / folder / filename
            if path.is_file():
                logging.info("Медиа найдено: %s", path.relative_to(BASE))
            else:
                logging.warning("Медиа отсутствует: %s", path.relative_to(BASE))


async def main():
    logging.basicConfig(level=logging.INFO,format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    if not BOT_TOKEN:
        raise RuntimeError("Не задан BOT_TOKEN в переменных окружения Render.")
    audit_media()
    await db.init()
    bot=Bot(BOT_TOKEN,default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    http_runner=await run_http()
    background=[asyncio.create_task(reminder_loop(bot))]
    if yk_api_enabled():
        background.append(asyncio.create_task(yk_poll_loop(bot)))
    else:
        logging.warning("API ЮKassa не настроен: проверка заказов по ссылке приостановлена; существующие заказы сохранены.")
    try:
        logging.info("Bot is starting polling")
        await bot_dp.start_polling(bot)
    finally:
        for task in background:
            task.cancel()
        await asyncio.gather(*background,return_exceptions=True)
        await http_runner.cleanup()
        await bot.session.close()

if __name__=="__main__":
    asyncio.run(main())
