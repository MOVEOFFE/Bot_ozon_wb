import os
from pathlib import Path
from typing import List, Optional

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass


def _parse_admin_ids(raw: str) -> List[int]:
    ids: List[int] = []
    for part in (raw or "").split(","):
        part = part.strip()
        if part.isdigit():
            ids.append(int(part))
    return ids


APP_VERSION: str = "2.3.0"
BOT_TOKEN: str = os.getenv("BOT_TOKEN", "").strip()
DEEPSEEK_API_KEY: str = os.getenv("DEEPSEEK_API_KEY", "").strip()
DEEPSEEK_MODEL: str = os.getenv("DEEPSEEK_MODEL", "deepseek-chat").strip()
ADMIN_IDS: List[int] = _parse_admin_ids(os.getenv("ADMIN_IDS", ""))


def _resolve_database_url() -> str:
    """DATABASE_URL из окружения, иначе файл в постоянном каталоге данных.

    На хостинге (bothost) каталог /app пересобирается при обновлении из Git,
    а /app/data — постоянный том (платформа задаёт DATA_DIR=/app/data).
    """
    explicit = os.getenv("DATABASE_URL", "").strip()
    if explicit:
        return explicit
    data_dir = Path(os.getenv("DATA_DIR", "").strip() or "data")
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
    except OSError:
        return "sqlite+aiosqlite:///vellio_bot.db"
    db_path = (data_dir / "vellio_bot.db").resolve()
    return f"sqlite+aiosqlite:///{db_path.as_posix()}"


def _parse_max_reply_length(raw: str, default: int = 1000) -> int:
    cleaned = (raw or "").strip()
    if not cleaned:
        return default
    try:
        value = int(cleaned)
    except ValueError:
        return default
    return max(200, value)


DATABASE_URL: str = _resolve_database_url()
TOKEN_ENCRYPTION_KEY: str = os.getenv("TOKEN_ENCRYPTION_KEY", "").strip()
AI_MAX_REPLY_LENGTH: int = _parse_max_reply_length(os.getenv("AI_MAX_REPLY_LENGTH", ""))

def _parse_int_in_range(raw: str, min_val: int, max_val: int, default: Optional[int] = None) -> Optional[int]:
    cleaned = (raw or "").strip()
    if not cleaned:
        return default
    try:
        val = int(cleaned)
    except ValueError:
        return default
    return val if min_val <= val <= max_val else default


YOOKASSA_SHOP_ID: str = os.getenv("YOOKASSA_SHOP_ID", "").strip()
YOOKASSA_SECRET_KEY: str = os.getenv("YOOKASSA_SECRET_KEY", "").strip()
YOOKASSA_RETURN_URL: str = os.getenv("YOOKASSA_RETURN_URL", "").strip() or "https://t.me/vellio_bot"
YOOKASSA_SEND_RECEIPT: bool = os.getenv("YOOKASSA_SEND_RECEIPT", "").strip().lower() in ("1", "true", "yes", "on")
YOOKASSA_VAT_CODE: int = _parse_int_in_range(os.getenv("YOOKASSA_VAT_CODE", ""), 1, 10, default=1) or 1
YOOKASSA_TAX_SYSTEM_CODE: Optional[int] = _parse_int_in_range(os.getenv("YOOKASSA_TAX_SYSTEM_CODE", ""), 1, 6, default=None)
