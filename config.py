import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")

def _int_env(name: str, default: int = 0) -> int:
    try:
        return int(os.getenv(name, str(default)).strip() or default)
    except ValueError:
        return default

@dataclass(frozen=True)
class Settings:
    bot_token: str = os.getenv("BOT_TOKEN", "").strip()
    admin_id: int = _int_env("ADMIN_ID")
    database_path: str = os.getenv("DATABASE_PATH", str(BASE_DIR / "data" / "bot.sqlite3"))
    payment_details: str = os.getenv("PAYMENT_DETAILS", "Реквизиты для оплаты пока не добавлены. Свяжитесь с Анной.")
    feedback_delay_minutes: int = _int_env("FEEDBACK_DELAY_MINUTES", 1440)
    reminder_poll_seconds: int = max(10, _int_env("REMINDER_POLL_SECONDS", 30))
    session_url: str = os.getenv("ANNA_TELEGRAM", "https://t.me/HathorAnn")
    bot_username: str = os.getenv("BOT_USERNAME", "MirPraktikBot")

settings = Settings()
