import html
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery

from database import Shop


def escape(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=False)


def shorten(value: Any, length: int) -> str:
    text = "" if value is None else str(value)
    if len(text) <= length:
        return text
    return text[: max(0, length - 1)].rstrip() + "…"


def parse_review_date(date_str: Any) -> Optional[datetime]:
    if not date_str:
        return None
    raw = str(date_str).strip()
    for candidate in (raw, raw.replace("Z", "+00:00")):
        try:
            parsed = datetime.fromisoformat(candidate)
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    if raw.isdigit():
        try:
            return datetime.fromtimestamp(int(raw), tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def is_date_fresh(date_str: str, max_days: int) -> bool:
    if not max_days or not date_str:
        return True
    parsed = parse_review_date(date_str)
    if parsed is None:
        logging.warning(f"Не удалось разобрать дату отзыва {date_str!r} — отзыв считается свежим")
        return True
    return parsed >= datetime.now(timezone.utc) - timedelta(days=max_days)


def media_count(value: Any) -> int:
    if not value:
        return 0
    if isinstance(value, (list, tuple)):
        return len(value)
    if isinstance(value, (int, float)):
        return max(0, int(value))
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return 1


def stop_words_for(shop: Shop) -> list[str]:
    return [word.strip().lower() for word in re.split(r"[,;\n]+", shop.stop_words or "") if word.strip()]


def resolve_shop_signature(shop: Shop) -> str:
    if shop.signature_text is None:
        return f"С уважением, {shop.name}"
    return shop.signature_text.strip()


def is_valid_header_secret(value: str, max_len: int = 5000) -> bool:
    cleaned = (value or "").strip()
    if not cleaned or len(cleaned) > max_len:
        return False
    if not cleaned.isascii() or any(ch.isspace() for ch in cleaned):
        return False
    return all(32 < ord(ch) < 127 for ch in cleaned)


def has_stop_word(text: str, shop: Shop) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in stop_words_for(shop))


def ignored_skus_for(shop: Shop) -> set[str]:
    raw = getattr(shop, "ignored_skus", None) or ""
    return {part.strip().lower() for part in re.split(r"[,;\s]+", raw) if part.strip()}


def is_sku_ignored(candidates, shop: Shop) -> bool:
    ignored = ignored_skus_for(shop)
    if not ignored:
        return False
    for item in candidates:
        if item is not None and str(item).strip().lower() in ignored:
            return True
    return False


def effective_review_text(raw_text: str, rating: int) -> str:
    return raw_text if raw_text else f"[Покупатель поставил оценку {rating} из 5 звёзд без текстового отзыва]"


def format_wb_review_text(feedback: dict) -> str:
    text = (feedback.get("text") or "").strip()
    pros = (feedback.get("pros") or "").strip()
    cons = (feedback.get("cons") or "").strip()
    if not pros and not cons:
        return text
    parts = []
    if text:
        parts.append(f"Комментарий: {text}")
    if pros:
        parts.append(f"Достоинства: {pros}")
    if cons:
        parts.append(f"Недостатки: {cons}")
    return "\n".join(parts)


def format_human_api_error(marketplace: str, status_code: int, raw_text: str = "") -> str:
    text = (raw_text or "").lower()
    if marketplace == "ozon":
        if status_code == 401:
            return "Неверный или удалённый Client-Id / Api-Key Ozon."
        if status_code == 403 or "code: 7" in text or '"code":7' in text:
            return "Нет доступа к отзывам Ozon. Проверьте права API-ключа («Отзывы») и наличие подписки Ozon Premium Plus / PRO."
    else:
        if status_code == 401:
            return "Токен WB истёк или удалён. Создайте новый токен в ЛК WB Партнёры и обновите его в настройках магазина."
        if status_code == 403:
            return "У токена WB нет прав на публикацию ответов. При создании токена выберите категорию «Вопросы и отзывы» и выключите опцию «Только чтение»."
    if status_code == 429:
        return "Маркетплейс временно ограничил частоту запросов (429). Бот повторит попытку автоматически."
    if 500 <= status_code < 600:
        return "Сервер маркетплейса временно недоступен."
    if status_code:
        return f"Ошибка API маркетплейса ({status_code})."
    return "Сетевая ошибка при обращении к маркетплейсу."


def extract_review_photo_urls(review: dict, marketplace: str) -> list:
    urls = []
    if marketplace in ("wb", "wildberries"):
        for item in review.get("photoLinks") or []:
            if isinstance(item, dict):
                url = item.get("fullSize") or item.get("miniSize")
                if url:
                    urls.append(url)
    else:
        for item in review.get("photos") or []:
            if isinstance(item, dict):
                url = item.get("url")
                if url:
                    urls.append(url)
    result = []
    for u in urls:
        if isinstance(u, str) and u.startswith(("http://", "https://")):
            result.append(u)
            if len(result) >= 5:
                break
    return result


async def safe_callback_answer(call: CallbackQuery, text: Optional[str] = None, show_alert: bool = False):
    try:
        await call.answer(text=text, show_alert=show_alert)
    except TelegramBadRequest:
        pass
