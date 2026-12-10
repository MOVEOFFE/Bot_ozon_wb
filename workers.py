import asyncio
import json
import logging
import os
import shutil
import sys
import tempfile
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

from aiogram import Bot
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter
from aiogram.types import FSInputFile, InlineKeyboardButton, InlineKeyboardMarkup, InputMediaPhoto

from ai_generator import AIGenerationError, DeepSeekReplyGenerator, limit_reply_length
from config import ADMIN_IDS, AI_MAX_REPLY_LENGTH, DEEPSEEK_API_KEY
from database import (
    ADD_ON_PACKAGES,
    REFERRAL_BONUS_INVITER,
    Shop,
    TARIFFS,
    add_extra_replies,
    check_and_mark_low_quota_warning,
    claim_pending_approval,
    cleanup_old_db_records,
    create_consistent_db_backup,
    create_pending_approval,
    downgrade_expired_users,
    get_cached_product_context,
    get_decrypted_ozon_key,
    get_decrypted_wb_token,
    get_or_create_user,
    get_pending_payments,
    get_recent_logs,
    get_running_shops,
    get_shop_by_id,
    get_shops_due_for_weekly_report,
    get_users_due_for_onboarding_nudge,
    get_users_expiring_soon,
    get_weekly_digest_data,
    grant_subscription,
    increment_shop_error_streak,
    is_review_pending,
    is_review_processed,
    mark_review_processed,
    mark_shop_weekly_report_sent,
    mark_user_expiry_notified,
    mark_user_onboarding_nudge_sent,
    normalize_marketplace,
    record_published_reply,
    release_reply_quota,
    reserve_reply_quota,
    reset_shop_error_streak,
    reward_referrer_on_first_payment,
    set_cached_product_context,
    set_shop_all_caught_up,
    update_pending_approval,
    update_pending_payment_conditional,
    update_shop,
    vacuum_database,
)
from ozon_client import OzonClient
from states import AGE_LABELS
from text_utils import (
    effective_review_text,
    escape,
    extract_review_photo_urls,
    format_human_api_error,
    format_wb_review_text,
    has_stop_word,
    is_date_fresh,
    is_sku_ignored,
    media_count,
    resolve_shop_signature,
    shorten,
)
from wb_client import WildberriesClient
from yookassa_service import get_payment_status


def _bot_dep(name: str, default):
    bot_mod = sys.modules.get("bot")
    if bot_mod is not None and hasattr(bot_mod, name):
        return getattr(bot_mod, name)
    return default


@dataclass
class NormalizedReview:
    review_id: str
    product_name: str
    rating: int
    raw_text: str
    photos_count: int
    videos_count: int
    sku: Optional[str]
    raw_payload: dict


@dataclass
class NormalizedQuestion:
    raw_id: str
    product_name: str
    question_text: str
    sku: Optional[str]
    raw_payload: Optional[dict] = None


def _extract_wb_inline_hint(payload: Optional[dict]) -> str:
    if not isinstance(payload, dict):
        return ""
    details = payload.get("productDetails") or {}
    bits = []
    color = str(payload.get("color") or details.get("color") or "").strip()
    size = str(payload.get("sizeName") or details.get("size") or "").strip()
    if color:
        bits.append(f"Цвет: {color}")
    if size:
        bits.append(f"Размер: {size}")
    return "; ".join(bits)


async def resolve_product_context(
    shop_id: int,
    marketplace: str,
    sku: Optional[str],
    client: Any = None,
    inline_hint: str = "",
) -> str:
    cached: Optional[str] = None
    if sku:
        cached = await get_cached_product_context(shop_id, marketplace, str(sku))
        if cached is None and client is not None:
            fetch_fn = getattr(client, "get_product_card_context", None)
            if callable(fetch_fn):
                try:
                    fetched = await fetch_fn(sku)
                except Exception:
                    fetched = None
                if fetched is not None:
                    await set_cached_product_context(shop_id, marketplace, str(sku), fetched)
                    cached = fetched
    parts = [p.strip() for p in (inline_hint, cached or "") if p and p.strip()]
    joined = "\n".join(parts)
    return joined[:700] if len(joined) > 700 else joined


async def interruptible_sleep(duration: int, shop_id: int) -> bool:
    waited = 0
    while waited < duration:
        await asyncio.sleep(min(2, duration - waited))
        waited += 2
        shop = await get_shop_by_id(shop_id)
        if not shop or not shop.is_running or shop.is_archived:
            return False
    return True


def build_pending_keyboard(approval_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="✅ Опубликовать", callback_data=f"pa_{approval_id}_pub")],
        [
            InlineKeyboardButton(text="✏️ Свой текст", callback_data=f"pa_{approval_id}_edit"),
            InlineKeyboardButton(text="🪄 Правка с ИИ", callback_data=f"pa_{approval_id}_aiedit"),
        ],
        [
            InlineKeyboardButton(text="🔄 Другой вариант", callback_data=f"pa_{approval_id}_regen"),
            InlineKeyboardButton(text="⏭ Пропустить", callback_data=f"pa_{approval_id}_skip"),
        ],
    ])


def build_pending_text(approval) -> str:
    marketplace = "🔵 Ozon" if approval.marketplace == "ozon" else "🟣 WB"
    entry_type = getattr(approval, "entry_type", "review") or "review"
    if entry_type == "question":
        return (
            f"❓ <b>Вопрос покупателя на модерации</b> ({marketplace})\n\n"
            f"📦 Товар: <b>{escape(shorten(approval.product_name, 60))}</b>\n"
            f"💬 <b>Вопрос:</b> <i>{escape(shorten(approval.review_text, 500))}</i>\n\n"
            f"🤖 <b>Черновой ответ:</b>\n{escape(shorten(approval.proposed_reply, 800))}"
        )
    return (
        f"🛡 <b>Отзыв на модерации</b> ({marketplace})\n\n"
        f"⭐️ Оценка: <b>{approval.rating}⭐️</b> | Товар: <b>{escape(shorten(approval.product_name, 60))}</b>\n"
        f"💬 <b>Отзыв:</b> <i>{escape(shorten(approval.review_text, 500))}</i>\n\n"
        f"🤖 <b>Черновой ответ:</b>\n{escape(shorten(approval.proposed_reply, 800))}"
    )


async def _send_review_photos(bot: Bot, user_id: int, photo_urls: list):
    try:
        if len(photo_urls) == 1:
            await bot.send_photo(user_id, photo_urls[0], caption="📸 Фото покупателя к отзыву")
        elif len(photo_urls) > 1:
            media = [InputMediaPhoto(media=url) for url in photo_urls]
            media[0].caption = "📸 Фото покупателя к отзыву"
            await bot.send_media_group(user_id, media)
    except Exception as exc:
        logging.warning(f"Не удалось отправить фото отзыва: {exc}")


async def send_pending_approval(bot: Bot, approval) -> bool:
    try:
        photo_urls = []
        if approval.photo_urls:
            try:
                photo_urls = json.loads(approval.photo_urls)
            except Exception:
                photo_urls = []
        if photo_urls:
            await _send_review_photos(bot, approval.user_id, photo_urls)
        text = build_pending_text(approval)
        kb = build_pending_keyboard(approval.id)
        await bot.send_message(approval.user_id, text, reply_markup=kb, parse_mode="HTML")
        return True
    except Exception as exc:
        logging.error(f"Не удалось отправить отзыв на модерацию пользователю {approval.user_id}: {exc}")
        return False


async def _notify_quota_exhausted(bot: Bot, shop: Shop):
    try:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="💳 Тарифы и пакеты", callback_data="tariffs_menu")],
        ])
        await bot.send_message(
            shop.user_id,
            "⚠️ <b>Закончилась квота ответов.</b>\n"
            f"Магазин «{escape(shop.name)}» поставлен на паузу. Продлите тариф или докупите разовый пакет ответов, затем снова запустите магазин.",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        pass


async def _maybe_notify_low_quota(bot: Optional[Bot], user_id: int):
    if bot is None:
        return
    remaining = await check_and_mark_low_quota_warning(user_id)
    if remaining is None:
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Тарифы и пакеты", callback_data="tariffs_menu")],
    ])
    try:
        await bot.send_message(
            user_id,
            f"⏳ <b>Квота ответов подходит к концу</b> — осталось <b>{remaining}</b> шт.\n\n"
            "Продлите тариф или докупите разовый пакет ответов заранее, чтобы магазины не встали на паузу.",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        pass


async def notify_admins(bot: Bot, text: str):
    for admin_id in ADMIN_IDS:
        try:
            await bot.send_message(admin_id, text, parse_mode="HTML")
        except Exception:
            pass


async def _register_auth_failure(bot: Bot, shop: Shop, marketplace: str, status_code: int, raw_text: str = "") -> bool:
    """Считает подряд идущие ошибки авторизации. Возвращает True, если магазин остановлен."""
    human = format_human_api_error(marketplace, status_code, raw_text)
    streak = await increment_shop_error_streak(shop.id, human)
    if streak < 3:
        logging.warning(f"[{shop.name}] Ошибка авторизации API ({streak}/3): {human}")
        return False
    await update_shop(shop.id, is_running=False)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Обновить API-ключ", callback_data=f"update_key_{shop.id}")],
    ])
    try:
        await bot.send_message(
            shop.user_id,
            f"⚠️ <b>API-ключ магазина «{escape(shop.name)}» перестал работать.</b>\n\n"
            f"{escape(human)}\n\n"
            "Бот поставил магазин на паузу. Обновите ключ и запустите снова.",
            reply_markup=kb,
            parse_mode="HTML",
        )
    except Exception:
        pass
    return True


async def publish_pending_reply(approval, reply_text: str, bot: Optional[Bot] = None) -> tuple[bool, str]:
    if not await claim_pending_approval(approval.id):
        return False, "Отзыв уже обработан"
    shop = await get_shop_by_id(approval.shop_id)
    if not shop:
        await update_pending_approval(approval.id, status="pending")
        return False, "Магазин не найден"
    quota_source = await reserve_reply_quota(shop.user_id)
    if not quota_source:
        await update_pending_approval(approval.id, status="pending")
        return False, "Недостаточно квоты ответов"
    entry_type = getattr(approval, "entry_type", "review") or "review"
    raw_id = str(approval.review_id)
    if entry_type == "question" and raw_id.startswith("q:"):
        raw_id = raw_id[2:]
    ozon_cls = _bot_dep("OzonClient", OzonClient)
    wb_cls = _bot_dep("WildberriesClient", WildberriesClient)
    try:
        if entry_type == "question":
            if approval.marketplace == "ozon":
                if approval.sku is None or not str(approval.sku).strip().isdigit():
                    await release_reply_quota(shop.user_id, quota_source)
                    await update_pending_approval(approval.id, status="failed")
                    return False, "Не указан SKU товара для ответа на вопрос Ozon"
                client = ozon_cls(client_id=shop.ozon_client_id, api_key=get_decrypted_ozon_key(shop))
                await client.publish_question_answer(question_id=raw_id, sku=int(str(approval.sku).strip()), text=reply_text)
            else:
                client = wb_cls(api_token=get_decrypted_wb_token(shop))
                await client.publish_question_answer(question_id=raw_id, text=reply_text)
        elif approval.marketplace == "ozon":
            client = ozon_cls(client_id=shop.ozon_client_id, api_key=get_decrypted_ozon_key(shop))
            await client.publish_reply(review_id=approval.review_id, text=reply_text)
        else:
            client = wb_cls(api_token=get_decrypted_wb_token(shop))
            await client.publish_reply(feedback_id=approval.review_id, text=reply_text)
    except asyncio.CancelledError:
        await release_reply_quota(shop.user_id, quota_source)
        await update_pending_approval(approval.id, status="pending")
        raise
    except Exception as exc:
        await release_reply_quota(shop.user_id, quota_source)
        status_code = getattr(exc, "status_code", 0)
        if status_code in (401, 403):
            await update_pending_approval(approval.id, status="pending")
            human = format_human_api_error(approval.marketplace, status_code, str(exc))
            return False, f"Ошибка доступа API ({status_code}): {human}"
        if 400 <= status_code < 500 and status_code not in (408, 429):
            await mark_review_processed(shop.id, approval.marketplace, approval.review_id)
            await update_pending_approval(approval.id, status="failed")
            return False, f"Ошибка публикации ({status_code}): отзыв снят с модерации"
        await update_pending_approval(approval.id, status="pending")
        return False, f"Ошибка публикации: {exc}"

    try:
        await record_published_reply(
            shop.id, approval.marketplace, approval.review_id,
            approval.product_name, approval.rating,
            approval.review_text or "Без текста", reply_text,
            entry_type=entry_type,
            sku=getattr(approval, "sku", None),
        )
    except Exception:
        logging.critical(
            f"[{shop.name}] Ответ на отзыв {approval.review_id} опубликован, но не записан локально",
            exc_info=True,
        )
    await update_pending_approval(approval.id, status="approved")
    await _maybe_notify_low_quota(bot, shop.user_id)
    return True, "Опубликовано"


async def _process_target_reviews(
    bot: Bot,
    shop: Shop,
    ai: DeepSeekReplyGenerator,
    marketplace: str,
    badge_label: str,
    items: list[NormalizedReview],
    publish_fn: Callable,
    publish_delay: int,
    session_stats: Optional[dict] = None,
    had_api_error: bool = False,
    client: Any = None,
) -> bool:
    sleep_fn = _bot_dep("interruptible_sleep", interruptible_sleep)
    mp_upper = "Ozon" if marketplace == "ozon" else "WB"
    if not items:
        if had_api_error:
            return False
        if shop.notify_cycle_summary and not shop.all_caught_up_notified:
            await set_shop_all_caught_up(shop.id, True)
            age_text = AGE_LABELS.get(shop.max_age_days, f"последние {shop.max_age_days} дн.")
            try:
                await bot.send_message(
                    shop.user_id,
                    "✅ <b>Все отзывы отвечены!</b>\n\n"
                    f"🏪 Магазин: <b>[{badge_label}] {escape(shop.name)}</b>\n"
                    f"📅 Глубина: <b>{escape(age_text)}</b>\n\n"
                    "Бот продолжит следить за магазином и автоматически ответит на новые отзывы с теми же настройками. Можно отдыхать 😴",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return False

    tone = shop.tone_style or "standard"
    signature = resolve_shop_signature(shop)
    replied_in_cycle = 0
    recent_logs = await get_recent_logs(shop.id, limit=5)
    recent_replies = [log.reply_text for log in recent_logs if log.reply_text]

    for item in items:
        current_shop = await get_shop_by_id(shop.id)
        if not current_shop or not current_shop.is_running or current_shop.is_archived:
            return True

        user = await get_or_create_user(shop.user_id)
        if not user.is_admin and user.plan != "unlimited" and user.replies_quota_left <= 0 and user.extra_replies_balance <= 0:
            await update_shop(shop.id, is_running=False)
            await _notify_quota_exhausted(bot, shop)
            return False

        if not item.review_id or await is_review_processed(shop.id, marketplace, item.review_id):
            continue

        product_ctx = await resolve_product_context(
            shop.id,
            marketplace,
            item.sku,
            client=client,
            inline_hint=_extract_wb_inline_hint(item.raw_payload) if marketplace == "wb" else "",
        )
        try:
            reply = await ai.generate_reply(
                brand_name=shop.name,
                product_name=item.product_name,
                rating=item.rating,
                review_text=effective_review_text(item.raw_text, item.rating),
                photos_count=item.photos_count,
                videos_count=item.videos_count,
                tone_style=tone,
                signature=signature,
                custom_instructions=shop.custom_instructions,
                marketplace=marketplace,
                recent_replies=recent_replies[-5:],
                product_context=product_ctx or None,
            )
        except AIGenerationError as exc:
            logging.error(f"[{shop.name}] Генерация ответа {mp_upper} отложена: {exc}")
            return False
        reply = limit_reply_length(reply, signature, AI_MAX_REPLY_LENGTH)
        recent_replies.append(reply)

        # Премодерация негативных отзывов (1-3★)
        if shop.moderate_negative and item.rating <= 3:
            if not await is_review_pending(shop.id, marketplace, item.review_id):
                photo_urls = extract_review_photo_urls(item.raw_payload, marketplace)
                approval = await create_pending_approval(
                    shop_id=shop.id,
                    user_id=shop.user_id,
                    marketplace=marketplace,
                    review_id=item.review_id,
                    product_name=item.product_name,
                    rating=item.rating,
                    review_text=item.raw_text or "",
                    proposed_reply=reply,
                    sku=item.sku,
                    photo_urls=json.dumps(photo_urls) if photo_urls else None,
                )
                if approval:
                    await send_pending_approval(bot, approval)
            if not await sleep_fn(10, shop.id):
                return True
            continue

        current_shop = await get_shop_by_id(shop.id)
        if not current_shop or not current_shop.is_running or current_shop.is_archived:
            return True
        quota_source = await reserve_reply_quota(shop.user_id)
        if not quota_source:
            await update_shop(shop.id, is_running=False)
            await _notify_quota_exhausted(bot, shop)
            return False

        try:
            await publish_fn(item.review_id, reply)
        except asyncio.CancelledError:
            await release_reply_quota(shop.user_id, quota_source)
            raise
        except Exception as exc:
            await release_reply_quota(shop.user_id, quota_source)
            status_code = getattr(exc, "status_code", 0)
            if status_code in (401, 403):
                await _register_auth_failure(bot, shop, marketplace, status_code, str(exc))
                logging.error(f"[{shop.name}] Ошибка авторизации {mp_upper} {status_code} при публикации")
            elif 400 <= status_code < 500 and status_code not in (408, 429):
                await mark_review_processed(shop.id, marketplace, item.review_id)
                logging.error(f"[{shop.name}] Постоянная ошибка {mp_upper} {status_code}: отзыв {item.review_id} пропущен")
            else:
                logging.error(f"[{shop.name}] Временная ошибка публикации {mp_upper}: {exc}")
        else:
            try:
                recorded = await asyncio.shield(record_published_reply(
                    shop.id, marketplace, item.review_id, item.product_name, item.rating, item.raw_text or "Без текста", reply,
                    sku=item.sku,
                ))
            except Exception:
                logging.critical(
                    f"[{shop.name}] Ответ {mp_upper} {item.review_id} опубликован, но не записан локально. Магазин остановлен для сверки",
                    exc_info=True,
                )
                await update_shop(shop.id, is_running=False)
                return False
            if not recorded:
                logging.warning(f"[{shop.name}] Отзыв {mp_upper} {item.review_id} уже был зафиксирован параллельно")
            else:
                replied_in_cycle += 1
                if session_stats is not None:
                    session_stats["replies"] = session_stats.get("replies", 0) + 1
                logging.info(f"[{shop.name}] Ответ {mp_upper} опубликован на отзыв {item.review_id} ({item.rating}⭐️)")
                await _maybe_notify_low_quota(bot, shop.user_id)

        if not await sleep_fn(publish_delay, shop.id):
            return True

    if replied_in_cycle > 0 and shop.all_caught_up_notified:
        await set_shop_all_caught_up(shop.id, False)
    return True


async def _process_target_questions(
    bot: Bot,
    shop: Shop,
    ai: DeepSeekReplyGenerator,
    marketplace: str,
    items: list[NormalizedQuestion],
    client: Any = None,
):
    if not items:
        return
    sleep_fn = _bot_dep("interruptible_sleep", interruptible_sleep)
    tone = shop.tone_style or "standard"
    signature = resolve_shop_signature(shop)
    for item in items:
        current_shop = await get_shop_by_id(shop.id)
        if not current_shop or not current_shop.is_running or current_shop.is_archived:
            return
        user = await get_or_create_user(shop.user_id)
        if not user.is_admin and user.plan != "unlimited" and user.replies_quota_left <= 0 and user.extra_replies_balance <= 0:
            break
        product_ctx = await resolve_product_context(
            shop.id,
            marketplace,
            item.sku,
            client=client,
            inline_hint=_extract_wb_inline_hint(item.raw_payload) if marketplace == "wb" else "",
        )
        try:
            reply = await ai.generate_question_reply(
                brand_name=shop.name,
                product_name=item.product_name,
                question_text=item.question_text,
                tone_style=tone,
                signature=signature,
                custom_instructions=shop.custom_instructions,
                marketplace=marketplace,
                product_context=product_ctx or None,
            )
        except AIGenerationError:
            break
        reply = limit_reply_length(reply, signature, AI_MAX_REPLY_LENGTH)
        approval = await create_pending_approval(
            shop_id=shop.id,
            user_id=shop.user_id,
            marketplace=marketplace,
            review_id=f"q:{item.raw_id}",
            product_name=item.product_name,
            rating=0,
            review_text=item.question_text,
            proposed_reply=reply,
            sku=item.sku,
            entry_type="question",
        )
        if approval:
            await send_pending_approval(bot, approval)
        if not await sleep_fn(3, shop.id):
            return


async def process_ozon_queue(bot: Bot, shop: Shop, ai: DeepSeekReplyGenerator, session_stats: Optional[dict] = None) -> bool:
    fresh_shop = await get_shop_by_id(shop.id)
    if not fresh_shop or not fresh_shop.is_running or fresh_shop.is_archived:
        return False
    shop = fresh_shop

    api_key = get_decrypted_ozon_key(shop)
    if not shop.ozon_client_id or not api_key:
        logging.error(f"[{shop.name}] Ozon: отсутствуют Client ID или API Key")
        return False

    ozon_cls = _bot_dep("OzonClient", OzonClient)
    ozon = ozon_cls(client_id=shop.ozon_client_id, api_key=api_key)
    allowed_stars = [star for star in range(1, 6) if getattr(shop, f"reply_{star}_star", False)]
    if not allowed_stars:
        return False

    target_reviews = []
    last_id = ""
    seen_pages = set()
    had_api_error = False

    for _ in range(50):
        try:
            data = await ozon.get_unprocessed_reviews(limit=100, last_id=last_id)
        except Exception as exc:
            had_api_error = True
            status_code = getattr(exc, "status_code", 0)
            if status_code in (401, 403):
                if await _register_auth_failure(bot, shop, "ozon", status_code, str(exc)):
                    return False
            else:
                await reset_shop_error_streak(shop.id)
            logging.error(f"[{shop.name}] Ошибка API Ozon: {exc}")
            break
        await reset_shop_error_streak(shop.id)

        batch = data.get("reviews", [])
        if not batch:
            break

        stop_paging = False
        for review in batch:
            review_id = str(review.get("id") or "")
            if not review_id:
                continue
            if await is_review_processed(shop.id, "ozon", review_id) or await is_review_pending(shop.id, "ozon", review_id):
                continue
            if shop.max_age_days > 0 and not is_date_fresh(review.get("published_at", ""), shop.max_age_days):
                logging.info(
                    f"[{shop.name}] Ozon: отзыв {review_id} от {review.get('published_at')} старше "
                    f"{shop.max_age_days} дн. — пагинация остановлена"
                )
                stop_paging = True
                break
            if review.get("rating") not in allowed_stars:
                continue
            if review.get("status") == "PROCESSED":
                await mark_review_processed(shop.id, "ozon", review_id)
                continue
            if review.get("comments_amount", 0) > 0:
                try:
                    if await ozon.has_seller_comment(review_id):
                        await mark_review_processed(shop.id, "ozon", review_id)
                        continue
                except Exception as exc:
                    logging.warning(f"[{shop.name}] Ozon: не удалось проверить комментарии к отзыву {review_id}: {exc}")
                    continue
            if is_sku_ignored([review.get("sku"), review.get("offer_id"), review.get("product_id")], shop):
                continue
            raw_text = (review.get("text") or "").strip()
            if raw_text and has_stop_word(raw_text, shop):
                continue

            target_reviews.append(review)
            if len(target_reviews) >= 15:
                stop_paging = True
                break

        if stop_paging or not data.get("has_next"):
            break
        last_id = data.get("last_id", "")
        if not last_id or last_id in seen_pages:
            break
        seen_pages.add(last_id)

    logging.info(
        f"[{shop.name}] Ozon: к ответу {len(target_reviews)} отз. "
        f"(звёзды: {allowed_stars}, глубина: {shop.max_age_days} дн.)"
    )
    names = {}
    if target_reviews:
        skus = [review.get("sku") for review in target_reviews if review.get("sku") is not None]
        names = await ozon.get_product_names(skus)

    normalized: list[NormalizedReview] = []
    for review in target_reviews:
        sku = review.get("sku")
        sku_int = None
        if sku is not None:
            try:
                sku_int = int(sku)
            except (TypeError, ValueError):
                sku_int = None
        normalized.append(
            NormalizedReview(
                review_id=str(review.get("id") or ""),
                product_name=names.get(sku_int, "наш товар") if sku_int is not None else "наш товар",
                rating=int(review.get("rating") or 0),
                raw_text=(review.get("text") or "").strip(),
                photos_count=media_count(review.get("photos_amount")),
                videos_count=media_count(review.get("videos_amount")),
                sku=str(sku) if sku is not None else None,
                raw_payload=review,
            )
        )

    return await _process_target_reviews(
        bot=bot,
        shop=shop,
        ai=ai,
        marketplace="ozon",
        badge_label="🔵 Ozon",
        items=normalized,
        publish_fn=lambda rid, txt: ozon.publish_reply(review_id=rid, text=txt),
        publish_delay=45,
        session_stats=session_stats,
        had_api_error=had_api_error,
        client=ozon,
    )


async def process_wb_queue(bot: Bot, shop: Shop, ai: DeepSeekReplyGenerator, session_stats: Optional[dict] = None) -> bool:
    fresh_shop = await get_shop_by_id(shop.id)
    if not fresh_shop or not fresh_shop.is_running or fresh_shop.is_archived:
        return False
    shop = fresh_shop

    token = get_decrypted_wb_token(shop)
    if not token:
        logging.error(f"[{shop.name}] WB: отсутствует API-токен")
        return False

    wb_cls = _bot_dep("WildberriesClient", WildberriesClient)
    wb = wb_cls(api_token=token)
    allowed_stars = [star for star in range(1, 6) if getattr(shop, f"reply_{star}_star", False)]
    if not allowed_stars:
        logging.info(f"[{shop.name}] WB: не выбрана ни одна звезда для ответов")
        return False

    target_feedbacks = []
    page_size = 100
    stop_paging = False
    had_api_error = False

    for page in range(50):
        try:
            feedbacks = await wb.get_unprocessed_feedbacks(take=page_size, skip=page * page_size)
        except Exception as exc:
            had_api_error = True
            status_code = getattr(exc, "status_code", 0)
            if status_code in (401, 403):
                if await _register_auth_failure(bot, shop, "wb", status_code, str(exc)):
                    return False
            else:
                await reset_shop_error_streak(shop.id)
            logging.error(f"[{shop.name}] Ошибка API WB при получении отзывов: {exc}")
            break
        await reset_shop_error_streak(shop.id)
        if not feedbacks:
            break

        for feedback in feedbacks:
            feedback_id = str(feedback.get("id") or "")
            if not feedback_id or await is_review_processed(shop.id, "wb", feedback_id) or await is_review_pending(shop.id, "wb", feedback_id):
                continue
            if shop.max_age_days > 0 and not is_date_fresh(feedback.get("createdDate", ""), shop.max_age_days):
                logging.info(
                    f"[{shop.name}] WB: отзыв {feedback_id} от {feedback.get('createdDate')} старше "
                    f"{shop.max_age_days} дн. — пагинация остановлена"
                )
                stop_paging = True
                break
            rating = feedback.get("productValuation") or feedback.get("valuation") or 0
            if rating not in allowed_stars:
                continue
            details = feedback.get("productDetails") or {}
            if is_sku_ignored([details.get("nmId"), details.get("imtId"), details.get("supplierArticle")], shop):
                continue
            combined_text = format_wb_review_text(feedback)
            if combined_text and has_stop_word(combined_text, shop):
                continue

            target_feedbacks.append(feedback)
            if len(target_feedbacks) >= 15:
                stop_paging = True
                break

        if stop_paging or len(feedbacks) < page_size:
            break

    logging.info(
        f"[{shop.name}] WB: к ответу {len(target_feedbacks)} отз. "
        f"(звёзды: {allowed_stars}, глубина: {shop.max_age_days} дн.)"
    )
    normalized: list[NormalizedReview] = []
    for feedback in target_feedbacks:
        details = feedback.get("productDetails") or {}
        raw_sku = details.get("nmId") if details.get("nmId") is not None else details.get("supplierArticle")
        normalized.append(
            NormalizedReview(
                review_id=str(feedback.get("id") or ""),
                product_name=details.get("productName") or "наш товар",
                rating=int(feedback.get("productValuation") or feedback.get("valuation") or 0),
                raw_text=format_wb_review_text(feedback),
                photos_count=media_count(feedback.get("photoLinks")),
                videos_count=media_count(feedback.get("video")),
                sku=str(raw_sku) if raw_sku is not None else None,
                raw_payload=feedback,
            )
        )

    return await _process_target_reviews(
        bot=bot,
        shop=shop,
        ai=ai,
        marketplace="wb",
        badge_label="🟣 WB",
        items=normalized,
        publish_fn=lambda fid, txt: wb.publish_reply(feedback_id=fid, text=txt),
        publish_delay=20,
        session_stats=session_stats,
        had_api_error=had_api_error,
        client=wb,
    )


async def process_ozon_questions(bot: Bot, shop: Shop, ai: DeepSeekReplyGenerator):
    fresh_shop = await get_shop_by_id(shop.id)
    if not fresh_shop or not fresh_shop.is_running or fresh_shop.is_archived or not getattr(fresh_shop, "reply_questions", False):
        return
    shop = fresh_shop
    api_key = get_decrypted_ozon_key(shop)
    if not shop.ozon_client_id or not api_key:
        return
    ozon_cls = _bot_dep("OzonClient", OzonClient)
    ozon = ozon_cls(client_id=shop.ozon_client_id, api_key=api_key)
    try:
        data = await ozon.get_unprocessed_questions()
    except Exception as exc:
        status_code = getattr(exc, "status_code", 0)
        if status_code in (401, 403):
            await _register_auth_failure(bot, shop, "ozon", status_code, str(exc))
        logging.warning(f"[{shop.name}] Ozon вопросы: {exc}")
        return
    questions = data.get("questions", []) or []
    items: list[NormalizedQuestion] = []
    for q in questions:
        raw_id = str(q.get("id") or "")
        if not raw_id:
            continue
        q_key = f"q:{raw_id}"
        if await is_review_processed(shop.id, "ozon", q_key) or await is_review_pending(shop.id, "ozon", q_key):
            continue
        if shop.max_age_days > 0 and not is_date_fresh(q.get("published_at", ""), shop.max_age_days):
            continue
        sku = q.get("sku")
        if is_sku_ignored([sku, q.get("offer_id")], shop):
            continue
        q_text = (q.get("text") or "").strip()
        if not q_text or has_stop_word(q_text, shop):
            continue
        product_name = (q.get("product_name") or "").strip() or "наш товар"
        if product_name == "наш товар" and sku is not None:
            try:
                names = await ozon.get_product_names([int(sku)])
                product_name = names.get(int(sku), "наш товар")
            except Exception:
                pass
        items.append(
            NormalizedQuestion(
                raw_id=raw_id,
                product_name=product_name,
                question_text=q_text,
                sku=str(sku) if sku is not None else None,
                raw_payload=q,
            )
        )
        if len(items) >= 10:
            break
    await _process_target_questions(bot, shop, ai, "ozon", items, client=ozon)


async def process_wb_questions(bot: Bot, shop: Shop, ai: DeepSeekReplyGenerator):
    fresh_shop = await get_shop_by_id(shop.id)
    if not fresh_shop or not fresh_shop.is_running or fresh_shop.is_archived or not getattr(fresh_shop, "reply_questions", False):
        return
    shop = fresh_shop
    token = get_decrypted_wb_token(shop)
    if not token:
        return
    wb_cls = _bot_dep("WildberriesClient", WildberriesClient)
    wb = wb_cls(api_token=token)
    try:
        questions = await wb.get_unprocessed_questions(take=100, skip=0)
    except Exception as exc:
        status_code = getattr(exc, "status_code", 0)
        if status_code in (401, 403):
            await _register_auth_failure(bot, shop, "wb", status_code, str(exc))
        logging.warning(f"[{shop.name}] WB вопросы: {exc}")
        return
    items: list[NormalizedQuestion] = []
    for q in questions or []:
        raw_id = str(q.get("id") or "")
        if not raw_id:
            continue
        q_key = f"q:{raw_id}"
        if await is_review_processed(shop.id, "wb", q_key) or await is_review_pending(shop.id, "wb", q_key):
            continue
        if shop.max_age_days > 0 and not is_date_fresh(q.get("createdDate", ""), shop.max_age_days):
            continue
        details = q.get("productDetails") or {}
        if is_sku_ignored([details.get("nmId"), details.get("imtId"), details.get("supplierArticle")], shop):
            continue
        q_text = (q.get("text") or "").strip()
        if not q_text or has_stop_word(q_text, shop):
            continue
        items.append(
            NormalizedQuestion(
                raw_id=raw_id,
                product_name=details.get("productName") or "наш товар",
                question_text=q_text,
                sku=str(details.get("nmId")) if details.get("nmId") is not None else None,
                raw_payload=q,
            )
        )
        if len(items) >= 10:
            break
    await _process_target_questions(bot, shop, ai, "wb", items, client=wb)


async def process_single_shop(bot: Bot, shop: Shop, ai: DeepSeekReplyGenerator, session_stats: Optional[dict] = None):
    try:
        marketplace = str(shop.marketplace or "").strip().lower()
        if marketplace == "ozon":
            await process_ozon_queue(bot, shop, ai, session_stats)
            if getattr(shop, "reply_questions", False):
                await process_ozon_questions(bot, shop, ai)
        elif marketplace in ("wb", "wildberries"):
            await process_wb_queue(bot, shop, ai, session_stats)
            if getattr(shop, "reply_questions", False):
                await process_wb_questions(bot, shop, ai)
        else:
            logging.warning(f"[{shop.name}] Неизвестный маркетплейс: '{marketplace}'")
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception(f"Worker Error ({shop.name})")


SHOP_WORKER_TASKS: dict[int, asyncio.Task] = {}


async def stop_shop_worker(shop_id: int):
    task = SHOP_WORKER_TASKS.pop(shop_id, None)
    if task and not task.done():
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def _shop_reviews_loop(bot: Bot, shop_id: int, ai: DeepSeekReplyGenerator):
    try:
        while True:
            shop = await get_shop_by_id(shop_id)
            if not shop or not shop.is_running or shop.is_archived:
                return
            await process_single_shop(bot, shop, ai, {})
            await asyncio.sleep(60)
    except asyncio.CancelledError:
        raise
    except Exception:
        logging.exception(f"Фоновый поток магазина {shop_id} завершился с ошибкой")


async def background_reviews_worker(bot: Bot):
    ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
    try:
        while True:
            try:
                running_fn = _bot_dep("get_all_running_shops", get_running_shops)
                running_shops = await running_fn()
                running_ids = {shop.id for shop in running_shops}

                for shop_id in list(SHOP_WORKER_TASKS):
                    if shop_id not in running_ids:
                        task = SHOP_WORKER_TASKS.pop(shop_id)
                        task.cancel()

                for shop in running_shops:
                    task = SHOP_WORKER_TASKS.get(shop.id)
                    if task is None or task.done():
                        SHOP_WORKER_TASKS[shop.id] = asyncio.create_task(
                            _shop_reviews_loop(bot, shop.id, ai), name=f"reviews-shop-{shop.id}"
                        )
            except asyncio.CancelledError:
                raise
            except Exception:
                logging.exception("Global Worker Loop Error")
            await asyncio.sleep(10)
    finally:
        tasks = list(SHOP_WORKER_TASKS.values())
        SHOP_WORKER_TASKS.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)


async def send_subscription_warning(bot: Bot, user_id: int, date_label: str) -> bool:
    text = (
        f"⏳ Ваша подписка Vellio заканчивается <b>{escape(date_label)}</b>. "
        "Продлите её, чтобы магазины продолжили отвечать на отзывы."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Продлить тариф", callback_data="tariffs_menu")]
    ])
    for attempt in range(3):
        try:
            await bot.send_message(user_id, text, reply_markup=kb, parse_mode="HTML")
            return True
        except TelegramRetryAfter as exc:
            if attempt == 2:
                return False
            await asyncio.sleep(exc.retry_after)
        except TelegramForbiddenError:
            return True
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception(f"Не удалось предупредить пользователя {user_id} об окончании подписки")
            return False
    return False


async def process_onboarding_nudges_once(bot: Bot, now: Optional[datetime] = None) -> int:
    due_users = await get_users_due_for_onboarding_nudge(now)
    sent = 0
    text = (
        "👋 <b>Заметили, что вы ещё не подключили магазин к Vellio!</b>\n\n"
        "На вашем балансе уже доступны бесплатные пробные ответы, чтобы проверить ИИ в работе.\n"
        "Подключение Wildberries или Ozon занимает около 1 минуты по пошаговой шпаргалке внутри бота.\n\n"
        "Если нужна помощь с выпуском API-ключа — напишите в поддержку, подскажем!"
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="➕ Подключить первый магазин", callback_data="add_shop_start")],
        [InlineKeyboardButton(text="💬 Помощь с подключением", url="https://t.me/vellio_help")],
    ])
    for user in due_users:
        for attempt in range(2):
            try:
                await bot.send_message(user.user_id, text, reply_markup=kb, parse_mode="HTML")
                await mark_user_onboarding_nudge_sent(user.user_id)
                sent += 1
                break
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(exc.retry_after)
                    continue
            except TelegramForbiddenError:
                await mark_user_onboarding_nudge_sent(user.user_id)
                break
            except asyncio.CancelledError:
                raise
            except Exception:
                break
    return sent


async def background_subscription_worker(bot: Bot):
    while True:
        try:
            await process_onboarding_nudges_once(bot)
            for user in await get_users_expiring_soon():
                date_label = user.subscription_until.strftime("%d.%m.%Y") if user.subscription_until else "скоро"
                if await send_subscription_warning(bot, user.user_id, date_label):
                    await mark_user_expiry_notified(user.user_id)

            for report in await downgrade_expired_users():
                archived_list = report.get("archived_shops") or []
                archived_line = (
                    f"\nМагазины перенесены в архив: <b>{escape(', '.join(archived_list))}</b>."
                    if archived_list
                    else ""
                )
                kb = InlineKeyboardMarkup(inline_keyboard=[
                    [InlineKeyboardButton(text="💳 Продлить тариф", callback_data="tariffs_menu")]
                ])
                try:
                    await bot.send_message(
                        report["user_id"],
                        "⌛️ Срок действия вашей подписки истёк. Активирован пробный тариф.\n"
                        f"Прежний тариф: <b>{escape(report['old_plan'])}</b>.{archived_line}",
                        reply_markup=kb,
                        parse_mode="HTML",
                    )
                except TelegramRetryAfter as exc:
                    await asyncio.sleep(exc.retry_after)
                except Exception:
                    pass
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Subscription Worker Error")
        await asyncio.sleep(3600)


async def _fulfill_or_cancel_payment(bot: Optional[Bot], payment, status_data: dict, is_expired: bool = False) -> str:
    status = status_data.get("status")
    if status == "succeeded":
        if not await update_pending_payment_conditional(payment.id, "pending", "succeeded"):
            return "already"
        await get_or_create_user(payment.user_id)
        try:
            if payment.item_type == "plan":
                days = TARIFFS.get(payment.item_code, {}).get("days", 30)
                granted = await grant_subscription(payment.user_id, payment.item_code, days)
                if not granted:
                    raise RuntimeError(f"grant_subscription вернул False для тарифа {payment.item_code}")
            elif payment.item_type == "addon":
                replies = ADD_ON_PACKAGES.get(payment.item_code, {}).get("replies", 0)
                await add_extra_replies(payment.user_id, replies)
        except Exception:
            logging.exception(
                f"Оплата {payment.payment_id} получена, но выдача не удалась — возврат в pending"
            )
            await update_pending_payment_conditional(payment.id, "succeeded", "pending")
            return "error"
        if bot is not None:
            try:
                await bot.send_message(
                    payment.user_id,
                    "🎉 <b>Оплата получена! Ваш тариф/пакет активирован.</b>",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        inviter_id = await reward_referrer_on_first_payment(payment.user_id)
        if inviter_id and bot is not None:
            try:
                await bot.send_message(
                    inviter_id,
                    "🎉 <b>Бонус по реферальной программе!</b>\n"
                    f"Приглашённый вами селлер совершил первую оплату — вам начислено <b>+{REFERRAL_BONUS_INVITER} несгораемых ответов</b>.",
                    parse_mode="HTML",
                )
            except Exception:
                pass
        return "succeeded"
    if status == "canceled" or is_expired:
        await update_pending_payment_conditional(payment.id, "pending", "canceled")
        return "canceled"
    return "pending"


async def process_pending_payments_once(bot: Bot):
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    status_fn = _bot_dep("get_payment_status", get_payment_status)
    for payment in await get_pending_payments("pending"):
        is_expired = payment.created_at is not None and now_naive - payment.created_at > timedelta(hours=24)
        try:
            status_data = await status_fn(payment.payment_id)
        except Exception:
            status_data = None
        if not status_data:
            continue
        await _fulfill_or_cancel_payment(bot, payment, status_data, is_expired=is_expired)


async def background_payment_worker(bot: Bot):
    while True:
        try:
            await process_pending_payments_once(bot)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Payment Worker Error")
        await asyncio.sleep(30)


async def run_scheduled_db_maintenance(now_utc: Optional[datetime] = None) -> dict:
    now = now_utc or datetime.now(timezone.utc)
    stats = await cleanup_old_db_records(now=now.replace(tzinfo=None) if now.tzinfo else now)
    stats["vacuumed"] = await vacuum_database() if now.day == 1 else False
    if any(stats.get(k) for k in ("trimmed_logs", "deleted_approvals", "deleted_payments", "deleted_cache", "vacuumed")):
        logging.info(f"Обслуживание БД: {stats}")
    return stats


async def background_db_backup_worker(bot: Bot):
    while True:
        try:
            now = datetime.now(timezone.utc)
            next_run = now.replace(hour=1, minute=0, second=0, microsecond=0)  # 04:00 МСК = 01:00 UTC
            if now >= next_run:
                next_run += timedelta(days=1)
            await asyncio.sleep((next_run - now).total_seconds())
            await run_scheduled_db_maintenance()
            tmp_dir = tempfile.mkdtemp(prefix="vellio_backup_")
            dest = os.path.join(
                tmp_dir,
                f"vellio_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_utc.db",
            )
            try:
                await create_consistent_db_backup(dest)
                for admin_id in ADMIN_IDS:
                    try:
                        await bot.send_document(admin_id, FSInputFile(dest))
                    except Exception:
                        pass
            except Exception:
                logging.exception("DB backup worker error")
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("DB backup worker error")
            await asyncio.sleep(3600)


MSK_TZ = timezone(timedelta(hours=3))


def current_msk_week_key(now_utc: Optional[datetime] = None) -> str:
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_msk = now.astimezone(MSK_TZ)
    iso_year, iso_week, _ = now_msk.isocalendar()
    return f"{iso_year}-W{iso_week:02d}"


def is_weekly_digest_window(now_utc: Optional[datetime] = None) -> bool:
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    now_msk = now.astimezone(MSK_TZ)
    return now_msk.weekday() == 0 and 10 <= now_msk.hour < 22


def build_fallback_digest_summary(digest_data: dict) -> str:
    lines = ["📦 Проблемные товары"]
    for idx, item in enumerate((digest_data.get("problem_products") or [])[:5], start=1):
        pname = shorten(item.get("product_name") or "Без названия", 60)
        sku_part = f" (арт. {item['sku']})" if item.get("sku") else ""
        cnt = item.get("count", 0)
        samples = item.get("sample_texts") or []
        hint = shorten(samples[0], 140) if samples else "отзывы без текстового комментария"
        lines.append(f"{idx}. {pname}{sku_part} — {cnt} шт.: {hint}")
    empty_total = int(digest_data.get("empty_negative_count") or 0)
    if empty_total > 0:
        lines.append(f"\nБез текста: {empty_total} отз. — причина не указана покупателем.")
    return "\n".join(lines)


def _stylize_digest_sections(escaped_ai_text: str) -> str:
    text = escaped_ai_text
    for heading in ("🎯 Главные причины негатива", "📦 Проблемные товары", "💡 Рекомендация селлеру"):
        text = text.replace(heading, f"<b>{heading}</b>")
    return text


def format_weekly_digest_message(shop: Shop, digest_data: dict, ai_summary: Optional[str]) -> str:
    mp = normalize_marketplace(shop.marketplace)
    name_lower = (shop.name or "").strip().lower()
    if name_lower.startswith(("wb", "ozon", "вб", "озон")):
        mp_prefix = "🔵" if mp == "ozon" else "🟣"
    else:
        mp_prefix = "🔵 Ozon" if mp == "ozon" else "🟣 WB"

    by_star = digest_data["by_star"]
    pending_neg = digest_data.get("pending_negative_count", 0)
    neg_total = digest_data.get("negative_total_count", 0)
    pending_note = f" (из них {pending_neg} на модерации)" if pending_neg > 0 else ""

    header = (
        f"📊 <b>Еженедельный ИИ-дайджест:</b> {mp_prefix} <b>{escape(shop.name)}</b>\n\n"
        f"💬 <b>Отвечено за 7 дней:</b> {digest_data.get('replied_count', 0)} шт.\n"
        f"⭐️ <b>5★:</b> {by_star.get(5, 0)} | <b>4★:</b> {by_star.get(4, 0)} | "
        f"<b>3★:</b> {by_star.get(3, 0)} | <b>2★:</b> {by_star.get(2, 0)} | <b>1★:</b> {by_star.get(1, 0)}\n"
        f"⚠️ <b>Негативных (1–3⭐️):</b> {neg_total} шт.{pending_note}\n"
        "──────────────────\n"
    )
    if neg_total == 0:
        return header + "🎉 <b>Отличная неделя!</b> За последние 7 дней негативных отзывов (1–3⭐️) не зафиксировано."

    raw_body = ai_summary or build_fallback_digest_summary(digest_data)
    body = _stylize_digest_sections(escape(raw_body))
    full_text = f"{header}🧠 <b>Выжимка и рекомендации ИИ:</b>\n{body}"
    if len(full_text) <= 3950:
        return full_text

    cut = full_text.rfind("\n", 0, 3930)
    if cut <= len(header):
        cut = 3930
    return full_text[:cut].rstrip() + "\n…"


async def generate_and_format_weekly_digest(
    shop: Shop,
    ai: DeepSeekReplyGenerator,
    days: int = 7,
    allow_fallback: bool = True,
) -> Optional[str]:
    data = await get_weekly_digest_data(shop.id, days=days)
    if data["replied_count"] == 0 and data["pending_negative_count"] == 0:
        return None
    ai_summary = None
    if data["negative_total_count"] > 0:
        ai_summary = await ai.generate_weekly_digest(shop.name, shop.marketplace, data)
        if ai_summary is None and not allow_fallback:
            return None
    return format_weekly_digest_message(shop, data, ai_summary)


async def process_weekly_digests_once(
    bot: Bot,
    ai: DeepSeekReplyGenerator,
    now_utc: Optional[datetime] = None,
) -> int:
    now = now_utc or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    if not is_weekly_digest_window(now):
        return 0

    week_key = current_msk_week_key(now)
    now_msk = now.astimezone(MSK_TZ)
    due_shops = await get_shops_due_for_weekly_report(week_key)
    sent = 0

    for shop in due_shops:
        data = await get_weekly_digest_data(shop.id, days=7)
        if data["replied_count"] == 0 and data["pending_negative_count"] == 0:
            await mark_shop_weekly_report_sent(shop.id, week_key)
            continue

        ai_summary = None
        if data["negative_total_count"] > 0:
            ai_summary = await ai.generate_weekly_digest(shop.name, shop.marketplace, data)
            if ai_summary is None and now_msk.hour < 18:
                continue

        text = format_weekly_digest_message(shop, data, ai_summary)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="📊 Статистика магазина", callback_data=f"shop_stats_{shop.id}_7")],
        ])
        for attempt in range(2):
            try:
                await bot.send_message(shop.user_id, text, reply_markup=kb, parse_mode="HTML")
                await mark_shop_weekly_report_sent(shop.id, week_key)
                sent += 1
                break
            except TelegramRetryAfter as exc:
                if attempt == 0:
                    await asyncio.sleep(exc.retry_after)
                    continue
            except TelegramForbiddenError:
                await mark_shop_weekly_report_sent(shop.id, week_key)
                break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logging.warning(f"[{shop.name}] Не удалось отправить еженедельный дайджест: {exc}")
                break
        await asyncio.sleep(0.2)

    return sent


async def background_weekly_digest_worker(bot: Bot):
    ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
    while True:
        try:
            await process_weekly_digests_once(bot, ai)
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.exception("Weekly Digest Worker Error")
        await asyncio.sleep(300)
