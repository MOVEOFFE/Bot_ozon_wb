import asyncio
import html
import json
import logging
import os
import re
import shutil
import tempfile
import time
import urllib.parse
from datetime import datetime, timezone, timedelta
from typing import Any, Optional, Union

from aiogram import Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

import config
from admin_router import LEGACY_MENU_TEXTS, MENU_TEXTS, admin_router
from ai_generator import AIGenerationError, DeepSeekReplyGenerator, limit_reply_length
from billing_router import (
    billing_router,
    build_tariffs_keyboard,
    build_tariffs_text,
    cb_cancel_fsm,
    cb_check_payment,
    cb_edit_receipt_email,
    cb_pay_addon,
    cb_pay_plan,
    cb_promo_activate,
    cb_tariffs_menu,
    nav_tariffs,
    process_payment_email,
    process_profile_email,
    process_promo_code,
    show_tariffs,
    start_payment,
)
from config import ADMIN_IDS, AI_MAX_REPLY_LENGTH, APP_VERSION, BOT_TOKEN, DATABASE_URL, DEEPSEEK_API_KEY, TOKEN_ENCRYPTION_KEY
from http_client import close_http_session
from states import (
    AGE_LABELS,
    EMAIL_RE,
    TONE_LABELS,
    AddShopStates,
    EditPendingStates,
    EditSettingsStates,
    KeyUpdateStates,
    PaymentStates,
    TestAIStates,
)
from text_utils import (
    effective_review_text,
    escape,
    extract_review_photo_urls,
    format_human_api_error,
    format_wb_review_text,
    has_stop_word,
    ignored_skus_for,
    is_date_fresh,
    is_sku_ignored,
    is_valid_header_secret,
    media_count,
    parse_review_date,
    resolve_shop_signature,
    safe_callback_answer,
    shorten,
    stop_words_for,
)
from workers import (
    SHOP_WORKER_TASKS,
    _fulfill_or_cancel_payment,
    _maybe_notify_low_quota,
    _notify_quota_exhausted,
    _register_auth_failure,
    _send_review_photos,
    background_db_backup_worker,
    background_payment_worker,
    background_reviews_worker,
    background_subscription_worker,
    background_weekly_digest_worker,
    build_pending_keyboard,
    build_pending_text,
    format_weekly_digest_message,
    generate_and_format_weekly_digest,
    interruptible_sleep,
    is_weekly_digest_window,
    notify_admins,
    process_ozon_questions,
    process_ozon_queue,
    process_onboarding_nudges_once,
    process_pending_payments_once,
    process_single_shop,
    process_wb_questions,
    process_wb_queue,
    process_weekly_digests_once,
    publish_pending_reply,
    resolve_product_context,
    run_scheduled_db_maintenance,
    send_pending_approval,
    send_subscription_warning,
    stop_shop_worker,
)
from database import (
    ADD_ON_PACKAGES,
    PLAN_QUOTAS,
    PLAN_RANK,
    REFERRAL_BONUS_INVITEE,
    REFERRAL_BONUS_INVITER,
    Shop,
    ShopLimitError,
    TARIFFS,
    add_extra_replies,
    apply_referral_for_new_user,
    archive_shop,
    check_and_mark_low_quota_warning,
    check_shop_creation_allowed,
    check_shop_launch_allowed,
    claim_pending_approval,
    clear_shop_product_cache,
    create_pending_approval,
    create_pending_payment,
    create_shop,
    delete_shop,
    downgrade_expired_users,
    get_cached_product_context,
    get_decrypted_ozon_key,
    get_decrypted_wb_token,
    get_or_create_user,
    get_pending_approval,
    get_pending_approvals,
    get_pending_approvals_count,
    get_pending_counts_for_shops,
    get_pending_payment_by_id,
    get_pending_payments,
    get_promo_code,
    get_recent_logs,
    get_referral_stats,
    get_reply_counts_for_shops,
    get_running_shops,
    get_running_shops_stats,
    get_shop_analytics,
    get_shop_by_id,
    get_shop_reply_count,
    get_user_shops,
    get_users_expiring_soon,
    grant_subscription,
    init_db,
    is_review_pending,
    is_review_processed,
    mark_review_processed,
    mark_user_expiry_notified,
    normalize_marketplace,
    record_published_reply,
    redeem_promo_code,
    release_reply_quota,
    reserve_reply_quota,
    set_shop_all_caught_up,
    skip_pending_approval,
    update_pending_approval,
    update_pending_approval_reply,
    update_pending_payment,
    update_pending_payment_conditional,
    unarchive_shop,
    update_shop,
    update_user_email,
    update_user_profile,
    use_promo_code,
    _get_fernet,
    create_consistent_db_backup,
    get_user,
    increment_shop_error_streak,
    reset_shop_error_streak,
)
from ozon_client import OzonClient
from wb_client import WildberriesClient
from yookassa_service import create_payment, get_payment_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(levelname)s - %(message)s")

router = Router()
get_all_running_shops = get_running_shops


def get_main_menu_keyboard(is_admin: bool = False) -> ReplyKeyboardMarkup:
    buttons = [
        [KeyboardButton(text="🏪 Магазины"), KeyboardButton(text="📥 Модерация и ответы")],
        [KeyboardButton(text="👤 Профиль и тарифы"), KeyboardButton(text="❓ Помощь")],
    ]
    if is_admin:
        buttons.append([KeyboardButton(text="🛡 Супер-Админка")])
    return ReplyKeyboardMarkup(keyboard=buttons, resize_keyboard=True)


async def _maybe_refresh_legacy_keyboard(message: Message):
    if getattr(message, "text", None) in LEGACY_MENU_TEXTS:
        is_adm = message.from_user.id in ADMIN_IDS
        await message.answer("🔄 Меню обновлено:", reply_markup=get_main_menu_keyboard(is_adm))


async def get_main_dashboard_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    return await build_shops_catalog(user_id, offset=0)


async def get_shop_logs(shop_id: int, limit: int = 5, offset: int = 0):
    return await get_recent_logs(shop_id, limit=limit, offset=offset)


@router.message(CommandStart())
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()
    is_new = await get_user(message.from_user.id) is None
    user = await get_or_create_user(message.from_user.id)
    await update_user_profile(
        message.from_user.id,
        message.from_user.first_name,
        message.from_user.last_name,
        message.from_user.username,
    )
    parts = (message.text or "").strip().split(maxsplit=1)
    start_arg = parts[1].strip() if len(parts) > 1 else ""
    ref_applied = False
    inviter_id = None
    if is_new and start_arg.startswith("ref_") and start_arg[4:].isdigit():
        inviter_id = int(start_arg[4:])
        ref_applied = await apply_referral_for_new_user(message.from_user.id, inviter_id)
    if is_new:
        username = f" (@{message.from_user.username})" if message.from_user.username else ""
        await notify_admins(message.bot, f"🆕 Новый пользователь: {message.from_user.id}{username}")
    is_admin = user.is_admin or message.from_user.id in ADMIN_IDS
    text, kb = await get_main_dashboard_view(message.from_user.id)
    await message.answer(
        "👋 Рады приветствовать вас в <b>Vellio</b> — умном автоответчике для маркетплейсов!",
        reply_markup=get_main_menu_keyboard(is_admin),
    )
    if ref_applied and inviter_id:
        await message.answer(
            f"🎁 Вы перешли по приглашению! Вам начислено <b>+{REFERRAL_BONUS_INVITEE} бонусных ответов</b>."
        )
        try:
            await message.bot.send_message(
                inviter_id,
                "👋 По вашей реферальной ссылке зарегистрировался новый селлер! "
                f"После его первой оплаты вам автоматически начислится <b>+{REFERRAL_BONUS_INVITER} несгораемых ответов</b>.",
                parse_mode="HTML",
            )
        except Exception:
            pass
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "refresh_main_dashboard")
async def cb_refresh_main_dashboard(call: CallbackQuery):
    text, kb = await get_main_dashboard_view(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb)
        await safe_callback_answer(call, "Статус обновлен!")
    except TelegramBadRequest:
        await safe_callback_answer(call)


async def build_profile_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    user = await get_or_create_user(user_id)
    shops = await get_user_shops(user_id, include_archived=False)
    running_count, _ = await get_running_shops_stats(user_id)

    total_replies = sum((await get_reply_counts_for_shops([shop.id for shop in shops])).values())
    unlimited = user.is_admin or user.plan == "unlimited"
    plan_label = "👑 Безлимит" if unlimited else user.plan.capitalize()
    quota_label = "Безлимитно" if unlimited else f"{user.replies_quota_left} шт."
    extra_label = "—" if unlimited else f"{user.extra_replies_balance} шт."
    if user.subscription_until:
        subscription_label = user.subscription_until.strftime("%d.%m.%Y %H:%M UTC")
    elif unlimited:
        subscription_label = "Не ограничен"
    else:
        subscription_label = "Пробный тариф"

    email_line = f"\n🧾 <b>E-mail для чеков:</b> <code>{escape(user.email)}</code>" if getattr(user, "email", None) else ""
    text = (
        "👤 <b>Личный кабинет селлера</b>\n\n"
        f"🆔 <b>Ваш ID:</b> <code>{user_id}</code>\n"
        f"📦 <b>Текущий тариф:</b> {escape(plan_label)}\n"
        f"⏳ <b>Срок действия:</b> {subscription_label}\n"
        f"💬 <b>Основная квота:</b> {quota_label}\n"
        f"🎁 <b>Доп. ответы (не сгорают):</b> {extra_label}{email_line}\n\n"
        f"🏪 <b>Активных магазинов:</b> {len(shops)} шт.\n"
        f"⚡️ <b>Магазинов в работе:</b> {running_count} шт.\n"
        f"🚀 <b>Всего ответов бота:</b> {total_replies} шт."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Тарифы и пакеты ответов", callback_data="tariffs_menu")],
        [
            InlineKeyboardButton(text="🎟 Промокод", callback_data="promo_activate"),
            InlineKeyboardButton(text="✉️ E-mail для чеков", callback_data="edit_receipt_email"),
        ],
        [InlineKeyboardButton(text=f"🤝 Реферальная программа (+{REFERRAL_BONUS_INVITER})", callback_data="referral_menu")],
        [InlineKeyboardButton(text="💬 Поддержка", url="https://t.me/vellio_help")],
    ])
    return text, kb


_BOT_USERNAME_CACHE: Optional[str] = None


async def _get_bot_username(bot_instance) -> str:
    global _BOT_USERNAME_CACHE
    if _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE
    if bot_instance is not None:
        try:
            me = await bot_instance.get_me()
            if getattr(me, "username", None):
                _BOT_USERNAME_CACHE = me.username
                return _BOT_USERNAME_CACHE
        except Exception:
            pass
    return "vellio_bot"


@router.callback_query(F.data == "referral_menu")
async def cb_referral_menu(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state is not None:
        await state.clear()
    stats = await get_referral_stats(call.from_user.id)
    bot_uname = await _get_bot_username(getattr(call, "bot", None))
    ref_link = f"https://t.me/{bot_uname}?start=ref_{call.from_user.id}"
    share_text = f"ИИ-автоответчик на отзывы WB и Ozon — +{REFERRAL_BONUS_INVITEE} бонусных ответов по ссылке:"
    share_url = (
        f"https://t.me/share/url?url={urllib.parse.quote(ref_link, safe='')}"
        f"&text={urllib.parse.quote(share_text, safe='')}"
    )
    text = (
        "🤝 <b>Реферальная программа Vellio</b>\n\n"
        f"• Ваш коллега получает <b>+{REFERRAL_BONUS_INVITEE} бонусных ответов</b> сразу при регистрации по ссылке.\n"
        f"• Вы получаете <b>+{REFERRAL_BONUS_INVITER} несгораемых ответов</b> после первой оплаты приглашённого.\n\n"
        f"🔗 <b>Ваша ссылка:</b>\n<code>{escape(ref_link)}</code>\n\n"
        f"📊 <b>Статистика:</b>\n"
        f"• Перешли по ссылке: <b>{stats['invited_count']}</b> чел.\n"
        f"• Совершили оплату: <b>{stats['rewarded_count']}</b> чел.\n"
        f"• Заработано ответов: <b>{stats['earned_replies']}</b> шт."
    )
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📤 Поделиться ссылкой", url=share_url)],
        [InlineKeyboardButton(text="⬅️ Назад в профиль", callback_data="profile_view")],
    ])
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


@router.message(F.text.in_({"👤 Профиль и тарифы", "👤 Мой профиль"}))
async def nav_profile(message: Message, state: FSMContext):
    await state.clear()
    await _maybe_refresh_legacy_keyboard(message)
    await update_user_profile(
        message.from_user.id,
        message.from_user.first_name,
        message.from_user.last_name,
        message.from_user.username,
    )
    text, kb = await build_profile_view(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "profile_view")
async def cb_profile_view(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state is not None:
        await state.clear()
    text, kb = await build_profile_view(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


@router.message(F.text.in_({"🏪 Магазины", "🏪 Мои магазины", "🎛 Главная панель"}))
async def nav_shops(message: Message, state: FSMContext):
    await state.clear()
    await _maybe_refresh_legacy_keyboard(message)
    await show_shops_catalog(message.from_user.id, message)


@router.callback_query(F.data == "goto_shops_catalog")
async def cb_goto_shops(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await show_shops_catalog(call.from_user.id, call.message, is_edit=True)
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("shops_page_"))
async def cb_shops_page(call: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        offset = max(0, int(call.data.rsplit("_", 1)[1]))
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректная страница", show_alert=True)
        return
    await show_shops_catalog(call.from_user.id, call.message, is_edit=True, offset=offset)
    await safe_callback_answer(call)


async def build_shops_catalog(user_id: int, offset: int = 0) -> tuple[str, InlineKeyboardMarkup]:
    all_shops = await get_user_shops(user_id, include_archived=True)
    shops = [s for s in all_shops if not s.is_archived]
    archived_count = len(all_shops) - len(shops)
    running_count, max_allowed = await get_running_shops_stats(user_id)
    running_display = f"{running_count}/{max_allowed}" if max_allowed != 99 else f"{running_count}/∞"

    if not shops:
        text = (
            "🏪 <b>Мои магазины</b>\n"
            f"⚡️ Слоты в работе: <code>{running_display}</code>\n\n"
            "У вас пока нет подключенных магазинов.\n"
            "Подключите Ozon или Wildberries, чтобы запустить автоответы:"
        )
        rows = [[InlineKeyboardButton(text="➕ Подключить магазин", callback_data="add_shop_start")]]
        if archived_count > 0:
            rows.append([InlineKeyboardButton(text=f"📦 Архив ({archived_count})", callback_data="shops_archive")])
        rows.append([InlineKeyboardButton(text="❓ Помощь и FAQ", callback_data="faq_menu")])
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    page_size = 10
    offset = max(0, min(offset, max(0, ((len(shops) - 1) // page_size) * page_size)))
    visible_shops = shops[offset : offset + page_size]
    all_ids = [s.id for s in shops]
    counts = await get_reply_counts_for_shops(all_ids)
    pending_counts = await get_pending_counts_for_shops(all_ids)
    total_all_replies = sum(counts.values())
    total_pending = sum(pending_counts.values())

    buttons = []
    for shop in visible_shops:
        marketplace = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
        status = "⚠️" if shop.last_error_text else ("🟢" if shop.is_running else "🔴")
        rcnt = counts.get(shop.id, 0)
        pcnt = pending_counts.get(shop.id, 0)
        pbadge = f" • 📥 {pcnt}" if pcnt > 0 else ""
        buttons.append([
            InlineKeyboardButton(
                text=f"{status} {marketplace} {shorten(shop.name, 26)} • 💬 {rcnt}{pbadge}",
                callback_data=f"shop_view_{shop.id}",
            )
        ])

    navigation = []
    if offset > 0:
        navigation.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"shops_page_{max(0, offset - page_size)}"))
    if offset + page_size < len(shops):
        navigation.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"shops_page_{offset + page_size}"))
    if navigation:
        buttons.append(navigation)

    if len(shops) >= 2:
        group_row = []
        if running_count > 0:
            group_row.append(InlineKeyboardButton(text="⏸ Пауза всем", callback_data="pause_all_shops"))
        if running_count < len(shops):
            group_row.append(InlineKeyboardButton(text="▶️ Запустить все", callback_data="resume_all_shops"))
        if group_row:
            buttons.append(group_row)

    allowed, current, maximum = await check_shop_creation_allowed(user_id)
    if allowed:
        buttons.append([InlineKeyboardButton(text="➕ Подключить магазин", callback_data="add_shop_start")])
    else:
        buttons.append([
            InlineKeyboardButton(text=f"⚠️ Лимит магазинов ({current}/{maximum})", callback_data="limit_alert")
        ])

    footer_row = [InlineKeyboardButton(text="🔄 Обновить", callback_data="refresh_main_dashboard")]
    if archived_count > 0:
        footer_row.append(InlineKeyboardButton(text=f"📦 Архив ({archived_count})", callback_data="shops_archive"))
    buttons.append(footer_row)

    pending_line = f"\n📥 Ждут модерации: <b>{total_pending}</b>" if total_pending > 0 else ""
    text = (
        f"🏪 <b>Мои магазины ({len(shops)})</b>\n"
        f"⚡️ Слоты: <code>{running_display}</code>  •  💬 Ответов: <b>{total_all_replies}</b>"
        f"{pending_line}\n\n"
        "Выберите магазин для настройки:"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def show_shops_catalog(
    user_id: int,
    message_or_call: Union[Message, CallbackQuery],
    is_edit: bool = False,
    offset: int = 0,
):
    text, kb = await build_shops_catalog(user_id, offset=offset)
    message = message_or_call.message if isinstance(message_or_call, CallbackQuery) else message_or_call
    if is_edit:
        try:
            await message.edit_text(text, reply_markup=kb)
            return
        except TelegramBadRequest:
            pass
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "limit_alert")
async def cb_limit_alert(call: CallbackQuery):
    allowed, current, maximum = await check_shop_creation_allowed(call.from_user.id)
    text = "Лимит уже не действует" if allowed else f"Достигнут лимит магазинов ({current}/{maximum})"
    await safe_callback_answer(call, text, show_alert=True)


def _format_stars_summary(shop: Shop) -> str:
    selected = [s for s in range(1, 6) if getattr(shop, f"reply_{s}_star", False)]
    if len(selected) == 5:
        return "1–5⭐️"
    if not selected:
        return "выкл"
    if len(selected) >= 3 and selected == list(range(selected[0], selected[-1] + 1)):
        return f"{selected[0]}–{selected[-1]}⭐️"
    return ", ".join(f"{s}⭐️" for s in selected)


async def build_shop_view(shop: Shop) -> tuple[str, InlineKeyboardMarkup]:
    marketplace = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
    status_text = "🟢 В работе" if shop.is_running else "🔴 На паузе"
    toggle_text = "⏸ Поставить на паузу" if shop.is_running else "▶️ Запустить бота"
    count = await get_shop_reply_count(shop.id)
    stars_summary = _format_stars_summary(shop)
    age_label = AGE_LABELS.get(shop.max_age_days, f"{shop.max_age_days} дн.")
    tone_label = TONE_LABELS.get(shop.tone_style, "Нейтральный")
    pending_count = await get_pending_approvals_count(shop.id, "pending")
    moderation_label = "ВКЛ" if shop.moderate_negative else "ВЫКЛ"
    questions_label = "ВКЛ" if getattr(shop, "reply_questions", False) else "ВЫКЛ"

    rows = [
        [InlineKeyboardButton(text=toggle_text, callback_data=f"toggle_run_{shop.id}")],
    ]
    if pending_count > 0 or shop.moderate_negative or getattr(shop, "reply_questions", False):
        rows.append([InlineKeyboardButton(text=f"📥 Модерация ({pending_count})", callback_data=f"pending_list_{shop.id}_0")])
    rows.extend([
        [
            InlineKeyboardButton(text="⚙️ Фильтры", callback_data=f"shop_filters_{shop.id}"),
            InlineKeyboardButton(text="🤖 Настройки ИИ", callback_data=f"shop_ai_{shop.id}"),
        ],
        [
            InlineKeyboardButton(text="📊 Статистика", callback_data=f"shop_stats_{shop.id}_30"),
            InlineKeyboardButton(text="📋 История", callback_data=f"logs_{shop.id}_0"),
        ],
        [
            InlineKeyboardButton(text="🧪 Тест ИИ", callback_data=f"testai_menu_{shop.id}"),
            InlineKeyboardButton(text="🔧 Управление", callback_data=f"shop_manage_{shop.id}"),
        ],
        [InlineKeyboardButton(text="⬅️ К магазинам", callback_data="goto_shops_catalog")],
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)

    custom_lines = []
    if shop.signature_text is not None:
        sig_val = "Без подписи" if shop.signature_text == "" else shorten(shop.signature_text, 60)
        custom_lines.append(f"• Подпись: <code>{escape(sig_val)}</code>")
    if shop.stop_words:
        custom_lines.append(f"• Стоп-слова: <code>{escape(shorten(shop.stop_words, 60))}</code>")
    if getattr(shop, "ignored_skus", None):
        custom_lines.append(f"• Игнор-артикулы: <code>{escape(shorten(shop.ignored_skus, 60))}</code>")
    if shop.custom_instructions:
        custom_lines.append(f"• Доп. инструкции: <code>{escape(shorten(shop.custom_instructions, 60))}</code>")

    custom_block = ("\n" + "\n".join(custom_lines)) if custom_lines else ""
    pending_line = f"\n📥 <b>В очереди на модерацию: {pending_count}</b>" if pending_count > 0 else ""

    text = (
        f"🏪 <b>{marketplace} {escape(shop.name)}</b>\n\n"
        f"Статус: <b>{status_text}</b>  •  💬 Ответов: <b>{count}</b>\n"
        f"⚙️ Оценки: <b>{stars_summary}</b>  •  📅 {age_label}  •  😊 {tone_label}\n"
        f"🛡 Модерация 1–3★: <b>{moderation_label}</b>  •  ❓ Вопросы: <b>{questions_label}</b>"
        f"{custom_block}"
        f"{pending_line}"
    )
    if shop.last_error_text:
        text += f"\n\n⚠️ <i>Последняя ошибка API: {escape(shop.last_error_text)}</i>"
    if not any(getattr(shop, f"reply_{star}_star", False) for star in range(1, 6)) and not getattr(shop, "reply_questions", False):
        text += (
            "\n\n⚠️ <i>Не выбрана ни одна оценка (1–5⭐) и выключены вопросы — "
            "бот сейчас ничего не обрабатывает.</i>"
        )
    elif shop.moderate_negative and not any(getattr(shop, f"reply_{star}_star", False) for star in (1, 2, 3)):
        text += (
            "\n\n⚠️ <i>Премодерация включена, но оценки 1-3⭐ не выбраны — "
            "негативные отзывы бот не обрабатывает.</i>"
        )
    return text, kb


async def build_shop_filters_view(shop: Shop) -> tuple[str, InlineKeyboardMarkup]:
    marketplace = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
    stars_row = [
        InlineKeyboardButton(
            text=f"{'✅' if getattr(shop, f'reply_{star}_star', False) else '❌'} {star}⭐️",
            callback_data=f"toggle_star_{shop.id}_{star}",
        )
        for star in range(1, 6)
    ]
    age_label = AGE_LABELS.get(shop.max_age_days, f"{shop.max_age_days} дн.")
    moderation_label = "ВКЛ" if shop.moderate_negative else "ВЫКЛ"
    questions_label = "ВКЛ" if getattr(shop, "reply_questions", False) else "ВЫКЛ"
    notify_label = "ВКЛ" if shop.notify_cycle_summary else "ВЫКЛ"
    weekly_label = "ВКЛ" if getattr(shop, "weekly_report_enabled", True) is not False else "ВЫКЛ"
    ignored_count = len(ignored_skus_for(shop))
    ignored_preview = escape(shorten(getattr(shop, "ignored_skus", None) or "Нет", 80))

    kb = InlineKeyboardMarkup(inline_keyboard=[
        stars_row,
        [InlineKeyboardButton(text="⚡️ Все 1–5⭐️ / Сбросить", callback_data=f"toggle_all_stars_{shop.id}")],
        [InlineKeyboardButton(text=f"📅 Глубина: {age_label}", callback_data=f"change_age_{shop.id}")],
        [
            InlineKeyboardButton(text=f"🛡 Модерация 1–3★: {moderation_label}", callback_data=f"toggle_moderation_{shop.id}"),
            InlineKeyboardButton(text=f"❓ Вопросы: {questions_label}", callback_data=f"toggle_questions_{shop.id}"),
        ],
        [
            InlineKeyboardButton(text=f"🔔 «Всё отвечено»: {notify_label}", callback_data=f"toggle_cycle_notify_{shop.id}"),
            InlineKeyboardButton(text=f"📅 Отчёт в ПН: {weekly_label}", callback_data=f"toggle_weekly_report_{shop.id}"),
        ],
        [InlineKeyboardButton(text=f"🚫 Артикулы ({ignored_count})", callback_data=f"edit_skus_{shop.id}")],
        [InlineKeyboardButton(text="⬅️ Назад к магазину", callback_data=f"shop_view_{shop.id}")],
    ])
    text = (
        f"⚙️ <b>Фильтры и режим: {marketplace} {escape(shop.name)}</b>\n\n"
        f"• Оценки: <b>{_format_stars_summary(shop)}</b>\n"
        f"• Глубина проверки: <b>{age_label}</b>\n"
        f"• Премодерация 1–3★: <b>{moderation_label}</b>\n"
        f"• Вопросы покупателей: <b>{questions_label}</b>\n"
        f"• Уведомление «всё отвечено»: <b>{notify_label}</b>\n"
        f"• ИИ-отчёт по ПН (10:00 МСК): <b>{weekly_label}</b>\n"
        f"• Игнор-артикулы: <code>{ignored_preview}</code>"
    )
    return text, kb


async def edit_shop_filters_view(call: CallbackQuery, shop: Shop):
    text, kb = await build_shop_filters_view(shop)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("shop_filters_"))
async def cb_shop_filters(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state:
        await state.clear()
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await edit_shop_filters_view(call, shop)
    await safe_callback_answer(call)


async def build_shop_ai_view(shop: Shop) -> tuple[str, InlineKeyboardMarkup]:
    marketplace = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
    tone_label = TONE_LABELS.get(shop.tone_style, "Нейтральный")
    sig_label = (
        "По умолчанию"
        if shop.signature_text is None
        else ("Без подписи" if shop.signature_text == "" else shorten(shop.signature_text, 80))
    )
    stops_label = shorten(shop.stop_words or "Нет", 100)
    instr_label = shorten(shop.custom_instructions or "Не заданы", 250)

    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text=f"🎭 Стиль: {tone_label}", callback_data=f"change_tone_{shop.id}"),
            InlineKeyboardButton(text="✍️ Подпись", callback_data=f"edit_sig_{shop.id}"),
        ],
        [
            InlineKeyboardButton(text="🧠 Инструкции ИИ", callback_data=f"edit_instr_{shop.id}"),
            InlineKeyboardButton(text="🛑 Стоп-слова", callback_data=f"edit_stops_{shop.id}"),
        ],
        [InlineKeyboardButton(text="🧪 Проверить ответ ИИ", callback_data=f"testai_menu_{shop.id}")],
        [InlineKeyboardButton(text="⬅️ Назад к магазину", callback_data=f"shop_view_{shop.id}")],
    ])
    text = (
        f"🤖 <b>Настройки ИИ: {marketplace} {escape(shop.name)}</b>\n\n"
        f"• Стиль общения: <b>{tone_label}</b>\n"
        f"• Подпись: <code>{escape(sig_label)}</code>\n"
        f"• Стоп-слова: <code>{escape(stops_label)}</code>\n"
        f"• Доп. инструкции: <code>{escape(instr_label)}</code>"
    )
    return text, kb


async def edit_shop_ai_view(call: CallbackQuery, shop: Shop):
    text, kb = await build_shop_ai_view(shop)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("shop_ai_"))
async def cb_shop_ai(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state:
        await state.clear()
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await edit_shop_ai_view(call, shop)
    await safe_callback_answer(call)


async def build_shop_manage_view(shop: Shop) -> tuple[str, InlineKeyboardMarkup]:
    marketplace = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
    api_status = f"⚠️ {escape(shop.last_error_text)}" if shop.last_error_text else "✅ Подключен"
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔑 Обновить API-ключ", callback_data=f"update_key_{shop.id}")],
        [
            InlineKeyboardButton(text="📦 В архив", callback_data=f"confirm_archive_{shop.id}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"confirm_delete_{shop.id}"),
        ],
        [InlineKeyboardButton(text="⬅️ Назад к магазину", callback_data=f"shop_view_{shop.id}")],
    ])
    text = (
        f"🔧 <b>Управление: {marketplace} {escape(shop.name)}</b>\n\n"
        f"• Статус API-ключа: {api_status}\n\n"
        "Архивация останавливает ответы и сохраняет историю; удаление стирает магазин безвозвратно."
    )
    return text, kb


async def edit_shop_manage_view(call: CallbackQuery, shop: Shop):
    text, kb = await build_shop_manage_view(shop)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("shop_manage_"))
async def cb_shop_manage(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state:
        await state.clear()
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await edit_shop_manage_view(call, shop)
    await safe_callback_answer(call)


async def edit_shop_view(call: CallbackQuery, shop: Shop):
    text, kb = await build_shop_view(shop)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("shop_view_"))
async def cb_shop_view(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state:
        await state.clear()
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await edit_shop_view(call, shop)
    await safe_callback_answer(call, "Статус обновлен")


@router.callback_query(F.data.startswith("toggle_run_"))
async def cb_toggle_run(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return

    if not shop.is_running:
        allowed, current, maximum = await check_shop_launch_allowed(call.from_user.id, shop.id)
        if not allowed:
            await safe_callback_answer(call, f"⚠️ Превышен лимит слотов ({current}/{maximum})", show_alert=True)
            return
        shop = await update_shop(shop.id, user_id=call.from_user.id, is_running=True)
        await safe_callback_answer(call, "Магазин запущен!")
    else:
        shop = await update_shop(shop.id, user_id=call.from_user.id, is_running=False)
        await stop_shop_worker(shop_id)
        await safe_callback_answer(call, "Магазин на паузе!")
    if shop:
        await edit_shop_view(call, shop)


@router.callback_query(F.data.startswith("toggle_star_"))
async def cb_toggle_star(call: CallbackQuery):
    parts = call.data.split("_")
    if len(parts) != 4:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    try:
        shop_id, star = int(parts[2]), int(parts[3])
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if star not in range(1, 6):
        await safe_callback_answer(call, "Некорректная оценка", show_alert=True)
        return

    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    shop = await update_shop(
        shop.id,
        user_id=call.from_user.id,
        all_caught_up_notified=False,
        **{f"reply_{star}_star": not getattr(shop, f"reply_{star}_star", False)},
    )
    if shop:
        await edit_shop_filters_view(call, shop)
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("toggle_all_stars_"))
async def cb_toggle_all_stars(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    new_value = not all(getattr(shop, f"reply_{star}_star", False) for star in range(1, 6))
    shop = await update_shop(
        shop.id,
        user_id=call.from_user.id,
        all_caught_up_notified=False,
        **{f"reply_{star}_star": new_value for star in range(1, 6)},
    )
    if shop:
        await edit_shop_filters_view(call, shop)
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("change_age_"))
async def cb_change_age_menu(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return

    buttons = []
    row = []
    for days, label in AGE_LABELS.items():
        row.append(InlineKeyboardButton(text=label, callback_data=f"set_age_{shop_id}_{days}"))
        if len(row) == 2:
            buttons.append(row)
            row = []
    if row:
        buttons.append(row)
    buttons.append([InlineKeyboardButton(text="⬅️ Назад в фильтры", callback_data=f"shop_filters_{shop_id}")])
    await call.message.edit_text(
        "📅 <b>Выберите глубину проверки отзывов:</b>\n"
        "Бот будет сканировать и отвечать только на отзывы за выбранный период:",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("set_age_"))
async def cb_set_age(call: CallbackQuery):
    parts = call.data.split("_")
    try:
        shop_id, days = int(parts[2]), int(parts[3])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if days not in AGE_LABELS:
        await safe_callback_answer(call, "Некорректный период", show_alert=True)
        return
    shop = await update_shop(shop_id, user_id=call.from_user.id, max_age_days=days, all_caught_up_notified=False)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await safe_callback_answer(call, "Глубина проверки обновлена!")
    await edit_shop_filters_view(call, shop)


@router.callback_query(F.data.startswith("change_tone_"))
async def cb_change_tone_menu(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return

    buttons = [
        [InlineKeyboardButton(text=f"😊 {label}", callback_data=f"set_tone_{shop_id}_{key}")]
        for key, label in TONE_LABELS.items()
    ]
    buttons.append([InlineKeyboardButton(text="⬅️ Назад в настройки ИИ", callback_data=f"shop_ai_{shop_id}")])
    await call.message.edit_text(
        "🎭 <b>Выберите тональность и стиль ответов ИИ:</b>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons),
    )
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("set_tone_"))
async def cb_set_tone(call: CallbackQuery):
    parts = call.data.split("_", 3)
    if len(parts) != 4:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    try:
        shop_id = int(parts[2])
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    tone_key = parts[3]
    if tone_key not in TONE_LABELS:
        await safe_callback_answer(call, "Неизвестный стиль", show_alert=True)
        return
    shop = await update_shop(shop_id, user_id=call.from_user.id, tone_style=tone_key)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await safe_callback_answer(call, f"Стиль изменен на: {TONE_LABELS[tone_key]}")
    await edit_shop_ai_view(call, shop)


@router.callback_query(F.data.startswith("edit_sig_"))
async def cb_edit_signature(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await state.update_data(target_shop_id=shop_id)
    await state.set_state(EditSettingsStates.edit_signature)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_ai_{shop_id}")]]
    )
    await call.message.edit_text(
        "✍️ <b>Введите подпись для ответов:</b>\n\n"
        "Например: <code>С уважением, команда Бренда</code>\n"
        "Или отправьте <code>-</code>, чтобы убрать подпись.",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


async def send_shop_view(message: Message, shop_id: int, user_id: int):
    shop = await get_shop_by_id(shop_id, user_id=user_id)
    if shop:
        text, kb = await build_shop_view(shop)
        await message.answer(text, reply_markup=kb)
    else:
        await message.answer("Магазин не найден или недоступен.")


@router.message(EditSettingsStates.edit_signature, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_new_signature(message: Message, state: FSMContext):
    if message.text is None:
        await message.answer("Отправьте текстовую подпись.")
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    if not shop_id or not await get_shop_by_id(shop_id, user_id=message.from_user.id):
        await state.clear()
        await message.answer("Магазин не найден или недоступен.")
        return
    new_signature = "" if message.text.strip() == "-" else message.text.strip()
    if len(new_signature) > 300:
        await message.answer("Подпись слишком длинная. Максимум 300 символов.")
        return
    await update_shop(shop_id, user_id=message.from_user.id, signature_text=new_signature)
    await state.clear()
    await message.answer("✅ Подпись успешно обновлена!")
    await send_shop_view(message, shop_id, message.from_user.id)


@router.callback_query(F.data.startswith("edit_stops_"))
async def cb_edit_stops(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await state.update_data(target_shop_id=shop_id)
    await state.set_state(EditSettingsStates.edit_stop_words)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_ai_{shop_id}")]]
    )
    await call.message.edit_text(
        "🛑 <b>Введите стоп-слова через запятую:</b>\n\n"
        "Если отзыв содержит любое из этих слов, бот не станет отвечать на него автоматически.\n"
        "Например: <code>брак, возврат, разбито, подделка</code>\n\n"
        "Отправьте <code>-</code>, чтобы очистить список стоп-слов.",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.message(EditSettingsStates.edit_stop_words, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_new_stop_words(message: Message, state: FSMContext):
    if message.text is None:
        await message.answer("Отправьте список стоп-слов текстом.")
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    if not shop_id or not await get_shop_by_id(shop_id, user_id=message.from_user.id):
        await state.clear()
        await message.answer("Магазин не найден или недоступен.")
        return
    stop_words = "" if message.text.strip() == "-" else message.text.strip()
    if len(stop_words) > 1000:
        await message.answer("Список слишком длинный. Максимум 1000 символов.")
        return
    await update_shop(shop_id, user_id=message.from_user.id, stop_words=stop_words)
    await state.clear()
    await message.answer("✅ Список стоп-слов обновлен!")
    await send_shop_view(message, shop_id, message.from_user.id)


async def build_moderation_hub_view(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    shops = await get_user_shops(user_id, include_archived=False)
    if not shops:
        return (
            "📥 <b>Модерация и история ответов</b>\n\n"
            "У вас пока нет подключенных магазинов.",
            InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="➕ Подключить магазин", callback_data="add_shop_start")],
            ]),
        )

    shop_ids = [shop.id for shop in shops]
    reply_counts = await get_reply_counts_for_shops(shop_ids)
    pending_counts = await get_pending_counts_for_shops(shop_ids)

    if len(shops) == 1:
        shop = shops[0]
        mp = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
        rcnt = reply_counts.get(shop.id, 0)
        pcnt = pending_counts.get(shop.id, 0)
        rows = []
        if pcnt > 0:
            rows.append([InlineKeyboardButton(text=f"📥 Проверить очередь ({pcnt})", callback_data=f"pending_list_{shop.id}_0")])
        rows.append([
            InlineKeyboardButton(text="📋 История ответов", callback_data=f"logs_{shop.id}_0"),
            InlineKeyboardButton(text="📊 Статистика", callback_data=f"shop_stats_{shop.id}_30"),
        ])
        rows.append([InlineKeyboardButton(text="⚙️ Открыть магазин", callback_data=f"shop_view_{shop.id}")])
        text = (
            f"📥 <b>Модерация и ответы: {mp} {escape(shop.name)}</b>\n\n"
            f"• Ожидают проверки: <b>{pcnt} шт.</b>\n"
            f"• Опубликовано ответов: <b>{rcnt} шт.</b>"
        )
        return text, InlineKeyboardMarkup(inline_keyboard=rows)

    total_pending = sum(pending_counts.values())
    total_replies = sum(reply_counts.values())
    rows = []
    for shop in shops:
        pcnt = pending_counts.get(shop.id, 0)
        if pcnt > 0:
            mp_dot = "🔵" if shop.marketplace == "ozon" else "🟣"
            rows.append([
                InlineKeyboardButton(
                    text=f"📥 Проверить: {mp_dot} {shorten(shop.name, 22)} ({pcnt})",
                    callback_data=f"pending_list_{shop.id}_0",
                )
            ])
    for shop in shops:
        mp_dot = "🔵" if shop.marketplace == "ozon" else "🟣"
        rcnt = reply_counts.get(shop.id, 0)
        rows.append([
            InlineKeyboardButton(text=f"📋 {mp_dot} {shorten(shop.name, 24)} ({rcnt})", callback_data=f"logs_{shop.id}_0"),
            InlineKeyboardButton(text="📊 Статистика", callback_data=f"shop_stats_{shop.id}_30"),
        ])
    rows.append([InlineKeyboardButton(text="🔄 Обновить", callback_data="moderation_hub")])
    text = (
        "📥 <b>Модерация и история ответов</b>\n"
        f"Ожидают проверки: <b>{total_pending}</b>  •  Отправлено: <b>{total_replies}</b>"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=rows)


@router.message(F.text.in_({"📥 Модерация и ответы", "💬 Ответы"}))
async def nav_answers_logs(message: Message, state: FSMContext):
    await state.clear()
    await _maybe_refresh_legacy_keyboard(message)
    text, kb = await build_moderation_hub_view(message.from_user.id)
    await message.answer(text, reply_markup=kb)


@router.callback_query(F.data == "moderation_hub")
async def cb_moderation_hub(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state is not None:
        await state.clear()
    text, kb = await build_moderation_hub_view(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("logs_"))
async def cb_show_logs(call: CallbackQuery):
    parts = call.data.split("_")
    try:
        shop_id = int(parts[1])
        offset = int(parts[2]) if len(parts) > 2 else 0
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if offset < 0:
        offset = 0

    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    limit = 3
    logs = await get_shop_logs(shop_id, limit=limit, offset=offset)
    if not logs and offset == 0:
        await safe_callback_answer(call, "В этом магазине еще нет опубликованных ответов", show_alert=True)
        return

    text = f"📋 <b>История ответов: {escape(shop.name)}</b>\n\n"
    for log in logs:
        rev_text = escape(shorten(log.review_text, 200)) if log.review_text else "<i>(текст архивирован)</i>"
        rep_text = escape(shorten(log.reply_text, 500)) if log.reply_text else "<i>(текст архивирован по сроку хранения)</i>"
        text += (
            f"⭐️ <b>Оценка:</b> {log.rating}⭐️ | <b>Товар:</b> {escape(shorten(log.product_name, 80))}\n"
            f"💬 <b>Отзыв:</b> <i>{rev_text}</i>\n\n"
            f"🤖 <b>Ответ:</b>\n{rep_text}\n"
            "──────────────────\n"
        )
    if not logs:
        text += "На этой странице записей больше нет.\n"
    if len(text) > 4000:
        cut = text.rfind("──────────────────\n", 0, 4000)
        if cut == -1:
            text = text[:4000]
        else:
            text = text[:cut + len("──────────────────\n")]
        text += "…"

    nav_buttons = []
    if offset > 0:
        nav_buttons.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"logs_{shop_id}_{max(0, offset - limit)}"))
    if len(logs) == limit:
        nav_buttons.append(InlineKeyboardButton(text="Вперед ➡️", callback_data=f"logs_{shop_id}_{offset + limit}"))
    rows = [nav_buttons] if nav_buttons else []
    rows.append([InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data=f"shop_view_{shop_id}")])
    try:
        await call.message.edit_text(text, reply_markup=InlineKeyboardMarkup(inline_keyboard=rows))
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("confirm_archive_"))
async def cb_confirm_archive(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⚠️ Да, архивировать", callback_data=f"do_archive_{shop_id}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_manage_{shop_id}")],
        ]
    )
    await call.message.edit_text(
        "Вы уверены, что хотите перенести магазин в архив? Он перестанет отвечать на отзывы.",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("do_archive_"))
async def cb_do_archive(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    success = await archive_shop(call.from_user.id, shop_id)
    await safe_callback_answer(call, "Магазин перенесен в архив" if success else "Магазин не найден или недоступен", show_alert=not success)
    if success:
        await stop_shop_worker(shop_id)
        await show_shops_catalog(call.from_user.id, call.message, is_edit=True)


@router.callback_query(F.data.startswith("confirm_delete_"))
async def cb_confirm_delete(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🗑 Да, полностью удалить", callback_data=f"do_delete_{shop_id}")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_manage_{shop_id}")],
        ]
    )
    await call.message.edit_text(
        "⚠️ <b>Внимание:</b> магазин и вся история ответов будут удалены безвозвратно. Продолжить?",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("do_delete_"))
async def cb_do_delete(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    success = await delete_shop(call.from_user.id, shop_id)
    await safe_callback_answer(call, "Магазин успешно удален" if success else "Магазин не найден или недоступен", show_alert=not success)
    if success:
        await stop_shop_worker(shop_id)
        await show_shops_catalog(call.from_user.id, call.message, is_edit=True)


@router.callback_query(F.data == "pause_all_shops")
async def cb_pause_all(call: CallbackQuery):
    shops = await get_user_shops(call.from_user.id, include_archived=False)
    changed = 0
    for shop in shops:
        if shop.is_running:
            await update_shop(shop.id, user_id=call.from_user.id, is_running=False)
            await stop_shop_worker(shop.id)
            changed += 1
    await safe_callback_answer(call, f"Магазинов поставлено на паузу: {changed}")
    text, kb = await get_main_dashboard_view(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.callback_query(F.data == "resume_all_shops")
async def cb_resume_all(call: CallbackQuery):
    shops = await get_user_shops(call.from_user.id, include_archived=False)
    resumed, skipped = 0, 0
    for shop in shops:
        if not shop.is_running:
            allowed, _, _ = await check_shop_launch_allowed(call.from_user.id, shop.id)
            if not allowed:
                skipped += 1
                continue
            await update_shop(shop.id, user_id=call.from_user.id, is_running=True)
            resumed += 1
    message = f"Запущено магазинов: {resumed}"
    if skipped:
        message += f"; пропущено из-за лимита тарифа: {skipped}"
    await safe_callback_answer(call, message, show_alert=bool(skipped))
    text, kb = await get_main_dashboard_view(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass


@router.message(F.text.in_({"❓ Помощь", "❓ Помощь и FAQ"}))
@router.callback_query(F.data == "faq_menu")
async def show_faq(event: Union[Message, CallbackQuery], state: Optional[FSMContext] = None):
    if state:
        await state.clear()
    if isinstance(event, Message):
        await _maybe_refresh_legacy_keyboard(event)
    faq_text = (
        "❓ <b>Помощь и FAQ</b>\n\n"
        "<b>Что умеет бот?</b>\n"
        "Автоматически отвечает на отзывы покупателей на Ozon и Wildberries с помощью AI-агента: "
        "учитывает оценку, текст отзыва и ваши инструкции, подбирает тон и подпись.\n\n"
        "<b>Возможности:</b>\n"
        "• Ответы по фильтру оценок (1–5⭐);\n"
        "• Глубина проверки (от 1 дня до «за всё время»);\n"
        "• Стоп-слова, подпись, стиль общения;\n"
        "• «Доп. инструкции для ИИ» — особенности вашего товара;\n"
        "• Премодерация отзывов 1–3⭐ (одобрение перед публикацией);\n"
        "• Журнал всех отправленных ответов.\n\n"
        "<b>Безопасно ли это для аккаунта?</b>\n"
        "Все запросы идут через официальный API Ozon Seller и Wildberries OpenAPI с безопасными интервалами.\n\n"
        "<b>Что такое глубина проверки?</b>\n"
        "Период в прошлое (от 1 дня до «за всё время»), в пределах которого бот ищет неотвеченные отзывы.\n\n"
        "<b>Тарифы (30 дней):</b>\n"
        "• Старт — 890 ₽: 1 слот, 200 ответов;\n"
        "• Базовый — 1690 ₽: 2 слота, 400 ответов;\n"
        "• Бизнес — 2490 ₽: 4 слота, 800 ответов;\n"
        "• PRO — 4990 ₽: 8 слотов, 2000 ответов.\n"
        "Плюс разовые пакеты ответов S/M/L (не сгорают).\n\n"
        "Подробнее и оплата — в разделе «👤 Профиль и тарифы»."
    )
    support_kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="💳 Тарифы и оплата", callback_data="tariffs_menu"),
            InlineKeyboardButton(text="💬 Написать в поддержку", url="https://t.me/vellio_help"),
        ],
    ])
    if isinstance(event, CallbackQuery):
        await event.message.answer(faq_text, reply_markup=support_kb)
        await safe_callback_answer(event)
    else:
        await event.answer(faq_text, reply_markup=support_kb)


@router.callback_query(F.data == "add_shop_start")
async def cb_add_shop_start(call: CallbackQuery, state: FSMContext):
    await state.clear()
    allowed, current, maximum = await check_shop_creation_allowed(call.from_user.id)
    if not allowed:
        await safe_callback_answer(call, f"Достигнут лимит магазинов ({current}/{maximum})", show_alert=True)
        return

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔵 Ozon", callback_data="add_mp_ozon")],
            [InlineKeyboardButton(text="🟣 Wildberries", callback_data="add_mp_wb")],
            [InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")],
        ]
    )
    await call.message.edit_text("🏪 <b>Выберите маркетплейс для подключения:</b>", reply_markup=kb)
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("add_mp_"))
async def cb_choose_marketplace(call: CallbackQuery, state: FSMContext):
    marketplace = {"add_mp_ozon": "ozon", "add_mp_wb": "wildberries"}.get(call.data)
    if not marketplace:
        await safe_callback_answer(call, "Неизвестный маркетплейс", show_alert=True)
        return
    await state.update_data(chosen_marketplace=marketplace)
    await state.set_state(AddShopStates.enter_name)
    marketplace_name = "Ozon" if marketplace == "ozon" else "Wildberries"
    await call.message.edit_text(
        f"🏷 <b>Введите внутреннее название для вашего магазина {marketplace_name}:</b>\n\n"
        f"Например: <code>Косметика Ozon</code> или <code>{marketplace_name} Основной</code>",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")]]
        ),
    )
    await safe_callback_answer(call)


@router.message(AddShopStates.enter_name, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_shop_name(message: Message, state: FSMContext):
    name = (message.text or "").strip()
    if not name:
        await message.answer("Введите название магазина текстом.")
        return
    if len(name) > 100:
        await message.answer("Название слишком длинное. Максимум 100 символов.")
        return
    await state.update_data(shop_name=name)
    data = await state.get_data()
    if data.get("chosen_marketplace") == "ozon":
        await state.set_state(AddShopStates.ozon_client_id)
        await message.answer(
            "🔑 <b>Шаг 1/2. Введите Client ID от API Ozon:</b>\n\n"
            "1️⃣ Откройте ЛК Ozon Seller → ⚙️ <b>Настройки</b> → <b>API ключи</b>.\n"
            "2️⃣ Скопируйте числовой <b>Client ID</b> вверху страницы.\n"
            "3️⃣ Отправьте его сюда одним сообщением.",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")]]),
        )
    else:
        await state.set_state(AddShopStates.wb_api_token)
        await message.answer(
            "🔑 <b>Введите API-токен Wildberries:</b>\n\n"
            "1️⃣ Откройте ЛК WB Партнёры → Профиль → Настройки → <b>Доступ к API</b>.\n"
            "2️⃣ Нажмите <b>«Создать новый токен»</b>.\n"
            "3️⃣ Выберите категории: ✅ <b>Вопросы и отзывы</b> и ✅ <b>Контент</b> (чтобы ИИ знал характеристики ваших товаров).\n"
            "4️⃣ Галочка <b>«Только на чтение»</b> должна быть <b>ВЫКЛЮЧЕНА</b>.\n\n"
            "<i>Сообщение с токеном бот сразу удалит из чата и сохранит ключ в зашифрованном виде.</i>",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")]]),
        )


@router.message(AddShopStates.ozon_client_id, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_ozon_client_id(message: Message, state: FSMContext):
    client_id = (message.text or "").strip()
    if not is_valid_header_secret(client_id, max_len=200):
        await message.answer("❌ Введите корректный Client ID без пробелов, переносов строк и кириллицы (до 200 символов).")
        return
    await state.update_data(ozon_client_id=client_id)
    await state.set_state(AddShopStates.ozon_api_key)
    await message.answer(
        "🔐 <b>Шаг 2/2. Введите API Key Ozon:</b>\n\n"
        "1️⃣ В том же разделе <b>API ключи</b> нажмите <b>«Сгенерировать ключ»</b>.\n"
        "2️⃣ Выберите роль <b>Admin</b> (или права на «Отзывы / Вопросы» и «Товары»).\n\n"
        "⚠️ У аккаунта Ozon должна быть активна подписка <b>Premium Plus / PRO</b>.\n"
        "<i>Сообщение с ключом бот сразу удалит из чата и сохранит в зашифрованном виде.</i>",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")]]),
    )


@router.message(AddShopStates.ozon_api_key, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_ozon_api_key(message: Message, state: FSMContext):
    key = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not is_valid_header_secret(key, max_len=1000):
        await message.answer(
            "❌ API Key Ozon содержит недопустимые символы (пробелы, переносы строк или кириллицу). "
            "Скопируйте ключ целиком без лишнего текста."
        )
        return

    data = await state.get_data()
    client_id = data.get("ozon_client_id")
    name = data.get("shop_name")
    if not client_id or not name or data.get("chosen_marketplace") != "ozon":
        await state.clear()
        await message.answer("Данные подключения устарели. Начните добавление магазина заново.")
        return

    status_message = await message.answer("🔄 Проверяем API-ключи Ozon...")
    ok, error = await OzonClient(client_id=client_id, api_key=key).verify_credentials()
    if not ok:
        await status_message.edit_text(
            f"❌ Ошибка валидации ключей Ozon: {escape(error)}\nПопробуйте снова или нажмите «Отмена».",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")]]),
        )
        return

    allowed, current, maximum = await check_shop_creation_allowed(message.from_user.id)
    if not allowed:
        await state.clear()
        await status_message.edit_text(f"❌ Достигнут лимит магазинов ({current}/{maximum}).")
        return

    try:
        shop = await create_shop(
            user_id=message.from_user.id,
            marketplace="ozon",
            name=name,
            ozon_client_id=client_id,
            ozon_api_key=key,
        )
    except ShopLimitError as exc:
        await state.clear()
        await status_message.edit_text(f"❌ {escape(str(exc))}.")
        return
    await notify_admins(message.bot, f"🏪 Подключён магазин [Ozon] «{escape(shop.name)}» от пользователя {message.from_user.id}")
    await state.clear()
    await status_message.edit_text(f"🎉 Магазин <b>{escape(shop.name)}</b> успешно подключен и готов к работе!")
    await show_shops_catalog(message.from_user.id, message)


@router.message(AddShopStates.wb_api_token, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_wb_token(message: Message, state: FSMContext):
    token = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not is_valid_header_secret(token, max_len=5000):
        await message.answer(
            "❌ API-токен Wildberries содержит недопустимые символы (пробелы, переносы строк или кириллицу). "
            "Скопируйте токен целиком без лишнего текста."
        )
        return

    data = await state.get_data()
    name = data.get("shop_name")
    if not name or data.get("chosen_marketplace") != "wildberries":
        await state.clear()
        await message.answer("Данные подключения устарели. Начните добавление магазина заново.")
        return

    status_message = await message.answer("🔄 Проверяем токен Wildberries...")
    ok, error = await WildberriesClient(api_token=token).verify_credentials()
    if not ok:
        await status_message.edit_text(
            f"❌ Ошибка валидации токена WB: {escape(error)}\nПопробуйте снова или нажмите «Отмена».",
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="goto_shops_catalog")]]),
        )
        return

    allowed, current, maximum = await check_shop_creation_allowed(message.from_user.id)
    if not allowed:
        await state.clear()
        await status_message.edit_text(f"❌ Достигнут лимит магазинов ({current}/{maximum}).")
        return

    try:
        shop = await create_shop(
            user_id=message.from_user.id,
            marketplace="wildberries",
            name=name,
            wb_token=token,
        )
    except ShopLimitError as exc:
        await state.clear()
        await status_message.edit_text(f"❌ {escape(str(exc))}.")
        return
    await notify_admins(message.bot, f"🏪 Подключён магазин [WB] «{escape(shop.name)}» от пользователя {message.from_user.id}")
    await state.clear()
    await status_message.edit_text(f"🎉 Магазин <b>{escape(shop.name)}</b> успешно привязан!")
    await show_shops_catalog(message.from_user.id, message)


async def _build_post_moderation_keyboard(shop_id: int) -> InlineKeyboardMarkup:
    rem = await get_pending_approvals_count(shop_id, "pending")
    rows = []
    if rem > 0:
        rows.append([InlineKeyboardButton(text=f"📥 Следующий на модерации ({rem})", callback_data=f"pending_list_{shop_id}_0")])
    rows.append([InlineKeyboardButton(text="⚙️ В магазин", callback_data=f"shop_view_{shop_id}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


@router.callback_query(F.data.startswith("pa_"))
async def cb_pending_action(call: CallbackQuery, state: Optional[FSMContext] = None):
    parts = call.data.split("_")
    if len(parts) != 3 or not parts[1].isdigit():
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    approval_id = int(parts[1])
    action = parts[2]
    approval = await get_pending_approval(approval_id)
    if not approval or approval.user_id != call.from_user.id:
        await safe_callback_answer(call, "Отзыв не найден или недоступен", show_alert=True)
        return

    if action == "pub":
        ok, message = await publish_pending_reply(approval, approval.proposed_reply or "", bot=getattr(call, "bot", None))
        await safe_callback_answer(call, message, show_alert=not ok)
        if ok:
            if state is not None and (await state.get_data()).get("pending_approval_id") == approval.id:
                await state.clear()
            post_kb = await _build_post_moderation_keyboard(approval.shop_id)
            try:
                await call.message.edit_text(
                    build_pending_text(approval) + "\n\n✅ <b>Опубликовано</b>",
                    reply_markup=post_kb,
                )
            except Exception:
                pass
        else:
            fresh_after = await get_pending_approval(approval.id)
            if fresh_after and fresh_after.status == "failed":
                post_kb = await _build_post_moderation_keyboard(approval.shop_id)
                try:
                    await call.message.edit_text(
                        build_pending_text(fresh_after) + "\n\n❌ <b>Снят с модерации (отзыв недоступен на площадке)</b>",
                        reply_markup=post_kb,
                    )
                except Exception:
                    pass
    elif action == "skip":
        if not await skip_pending_approval(approval.id):
            await safe_callback_answer(call, "Отзыв уже обработан", show_alert=True)
            return
        await mark_review_processed(approval.shop_id, approval.marketplace, approval.review_id)
        if state is not None and (await state.get_data()).get("pending_approval_id") == approval.id:
            await state.clear()
        await safe_callback_answer(call, "Отзыв пропущен")
        post_kb = await _build_post_moderation_keyboard(approval.shop_id)
        try:
            await call.message.edit_text(
                build_pending_text(approval) + "\n\n⏭ <b>Пропущен</b>",
                reply_markup=post_kb,
            )
        except Exception:
            pass
    elif action == "regen":
        if approval.status != "pending":
            await safe_callback_answer(call, "Отзыв уже обработан", show_alert=True)
            return
        shop = await get_shop_by_id(approval.shop_id)
        if not shop:
            await safe_callback_answer(call, "Магазин не найден", show_alert=True)
            return
        signature = resolve_shop_signature(shop)
        product_ctx = (
            await get_cached_product_context(shop.id, approval.marketplace, approval.sku)
            if getattr(approval, "sku", None)
            else None
        )
        ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
        try:
            if getattr(approval, "entry_type", "review") == "question":
                reply = await ai.generate_question_reply(
                    brand_name=shop.name,
                    product_name=approval.product_name or "наш товар",
                    question_text=approval.review_text or "",
                    tone_style=shop.tone_style or "standard",
                    signature=signature,
                    custom_instructions=shop.custom_instructions,
                    marketplace=approval.marketplace,
                    product_context=product_ctx or None,
                )
            else:
                reply = await ai.generate_reply(
                    brand_name=shop.name,
                    product_name=approval.product_name or "наш товар",
                    rating=approval.rating,
                    review_text=effective_review_text(approval.review_text or "", approval.rating),
                    tone_style=shop.tone_style or "standard",
                    signature=signature,
                    custom_instructions=shop.custom_instructions,
                    marketplace=approval.marketplace,
                    recent_replies=[approval.proposed_reply],
                    product_context=product_ctx or None,
                )
        except AIGenerationError:
            await safe_callback_answer(call, "Не удалось сгенерировать новый вариант. Попробуйте позже.", show_alert=True)
            return
        reply = limit_reply_length(reply, signature, AI_MAX_REPLY_LENGTH)
        if not await update_pending_approval_reply(approval.id, reply):
            await safe_callback_answer(call, "Отзыв уже обработан", show_alert=True)
            return
        fresh = await get_pending_approval(approval.id)
        if fresh:
            try:
                await call.message.edit_text(
                    build_pending_text(fresh), reply_markup=build_pending_keyboard(fresh.id), parse_mode="HTML"
                )
            except Exception:
                pass
        await safe_callback_answer(call, "Новый вариант готов")
    elif action == "edit":
        if approval.status != "pending":
            await safe_callback_answer(call, "Отзыв уже обработан", show_alert=True)
            return
        if state is not None:
            await state.update_data(pending_approval_id=approval.id)
            await state.set_state(EditPendingStates.waiting_text)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"pa_{approval.id}_cancel")],
        ])
        await call.message.answer(
            "✏️ <b>Введите новый текст ответа:</b>\n\n"
            "Бот обновит черновик и покажет предпросмотр перед публикацией.",
            reply_markup=kb,
        )
        await safe_callback_answer(call)
    elif action == "aiedit":
        if approval.status != "pending":
            await safe_callback_answer(call, "Отзыв уже обработан", show_alert=True)
            return
        if state is not None:
            await state.update_data(pending_approval_id=approval.id)
            await state.set_state(EditPendingStates.waiting_ai_hint)
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data=f"pa_{approval.id}_cancel")],
        ])
        await call.message.answer(
            "🪄 <b>Напишите, что нужно поправить в ответе ИИ:</b>\n\n"
            "Например: <code>добавь, что кабель лежит под картонным дном</code> или <code>сделай мягче</code>.",
            reply_markup=kb,
        )
        await safe_callback_answer(call)
    elif action == "cancel":
        if state is not None:
            await state.clear()
        try:
            await call.message.edit_text("❌ Правка отменена.", reply_markup=None)
        except Exception:
            pass
        await safe_callback_answer(call, "Правка отменена")
    else:
        await safe_callback_answer(call, "Неизвестное действие", show_alert=True)


@router.message(EditPendingStates.waiting_text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_pending_edit(message: Message, state: FSMContext):
    data = await state.get_data()
    approval_id = data.get("pending_approval_id")
    if not approval_id:
        await state.clear()
        return
    approval = await get_pending_approval(approval_id)
    if not approval or approval.user_id != message.from_user.id:
        await state.clear()
        await message.answer("Отзыв не найден.")
        return
    if approval.status != "pending":
        await state.clear()
        await message.answer("❌ Отзыв уже обработан.")
        return
    new_text = (message.text or "").strip()
    if not new_text:
        await message.answer("Отправьте текст ответа.")
        return
    if len(new_text) > 1500:
        await message.answer("Текст слишком длинный (максимум 1500 символов).")
        return
    if not await update_pending_approval_reply(approval.id, new_text):
        await state.clear()
        await message.answer("❌ Отзыв уже обработан.")
        return
    await state.clear()
    fresh = await get_pending_approval(approval.id)
    if fresh:
        await message.answer(
            "✏️ <b>Черновик обновлён!</b> Проверьте текст и нажмите «✅ Опубликовать»:\n\n" + build_pending_text(fresh),
            reply_markup=build_pending_keyboard(fresh.id),
        )


@router.message(EditPendingStates.waiting_ai_hint, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_pending_ai_edit(message: Message, state: FSMContext):
    data = await state.get_data()
    approval_id = data.get("pending_approval_id")
    if not approval_id:
        await state.clear()
        return
    approval = await get_pending_approval(approval_id)
    if not approval or approval.user_id != message.from_user.id:
        await state.clear()
        await message.answer("Отзыв не найден.")
        return
    if approval.status != "pending":
        await state.clear()
        await message.answer("❌ Отзыв уже обработан.")
        return
    hint = (message.text or "").strip()
    if not hint:
        await message.answer("Напишите указание для ИИ текстом.")
        return
    if len(hint) > 1000:
        await message.answer("Указание слишком длинное (максимум 1000 символов).")
        return
    shop = await get_shop_by_id(approval.shop_id)
    if not shop:
        await state.clear()
        await message.answer("Магазин не найден.")
        return
    signature = resolve_shop_signature(shop)
    product_ctx = (
        await get_cached_product_context(shop.id, approval.marketplace, approval.sku)
        if getattr(approval, "sku", None)
        else None
    )
    ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
    try:
        refined = await ai.refine_reply(
            brand_name=shop.name,
            product_name=approval.product_name or "наш товар",
            rating=approval.rating,
            review_text=approval.review_text or "",
            current_reply=approval.proposed_reply or "",
            seller_instruction=hint,
            tone_style=shop.tone_style or "standard",
            signature=signature,
            custom_instructions=shop.custom_instructions,
            marketplace=approval.marketplace,
            entry_type=getattr(approval, "entry_type", "review") or "review",
            product_context=product_ctx or None,
        )
    except AIGenerationError:
        await message.answer("❌ Не удалось обновить ответ через ИИ. Попробуйте ещё раз.")
        return
    refined = limit_reply_length(refined, signature, AI_MAX_REPLY_LENGTH)
    if not await update_pending_approval_reply(approval.id, refined):
        await state.clear()
        await message.answer("❌ Отзыв уже обработан.")
        return
    await state.clear()
    fresh = await get_pending_approval(approval.id)
    if fresh:
        await message.answer(
            "🪄 <b>Черновик обновлён с помощью ИИ!</b> Проверьте текст и нажмите «✅ Опубликовать»:\n\n" + build_pending_text(fresh),
            reply_markup=build_pending_keyboard(fresh.id),
        )


@router.callback_query(F.data.startswith("toggle_moderation_"))
async def cb_toggle_moderation(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    new_value = not bool(shop.moderate_negative)
    shop = await update_shop(shop.id, user_id=call.from_user.id, moderate_negative=new_value)
    if shop:
        await edit_shop_filters_view(call, shop)
    await safe_callback_answer(call, "Премодерация включена" if new_value else "Премодерация выключена")


@router.callback_query(F.data.startswith("edit_instr_"))
async def cb_edit_instructions(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await state.update_data(target_shop_id=shop_id)
    await state.set_state(EditSettingsStates.edit_instructions)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_ai_{shop_id}")]
    ])
    preview = escape(shorten(shop.custom_instructions or "Не заданы", 300))
    await call.message.edit_text(
        f"🧠 <b>Доп. инструкции для ИИ:</b>\n\n"
        f"Текущий текст (сокращённо):\n<code>{preview}</code>\n\n"
        "Введите новый текст инструкций (особенности товара, правила ответов).\n"
        "Отправьте <code>-</code>, чтобы очистить.",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.message(EditSettingsStates.edit_instructions, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_new_instructions(message: Message, state: FSMContext):
    if message.text is None:
        await message.answer("Отправьте текст инструкций.")
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    if not shop_id or not await get_shop_by_id(shop_id, user_id=message.from_user.id):
        await state.clear()
        await message.answer("Магазин не найден или недоступен.")
        return
    instructions = "" if message.text.strip() == "-" else message.text.strip()
    if len(instructions) > 1500:
        await message.answer("Текст слишком длинный (максимум 1500 символов).")
        return
    await update_shop(shop_id, user_id=message.from_user.id, custom_instructions=instructions)
    await state.clear()
    await message.answer("✅ Инструкции для ИИ обновлены!")
    await send_shop_view(message, shop_id, message.from_user.id)


@router.callback_query(F.data.startswith("pending_list_"))
async def cb_pending_list(call: CallbackQuery):
    parts = call.data.split("_")
    try:
        shop_id = int(parts[2])
        offset = int(parts[3]) if len(parts) > 3 else 0
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    pendings = await get_pending_approvals(shop_id, "pending")
    if not pendings:
        await safe_callback_answer(call, "Нет отзывов, ожидающих модерации", show_alert=True)
        return
    offset = max(0, min(offset, len(pendings) - 1))
    approval = pendings[offset]
    text = build_pending_text(approval) + f"\n\n📥 <b>{offset + 1} из {len(pendings)}</b>"
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️", callback_data=f"pending_list_{shop_id}_{offset - 1}"))
    if offset < len(pendings) - 1:
        nav.append(InlineKeyboardButton(text="➡️", callback_data=f"pending_list_{shop_id}_{offset + 1}"))
    nav.append(InlineKeyboardButton(text="🔙 В магазин", callback_data=f"shop_view_{shop_id}"))
    rows = build_pending_keyboard(approval.id).inline_keyboard + [nav]
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    try:
        await call.message.edit_text(text, reply_markup=kb)
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


async def main():
    if not BOT_TOKEN:
        raise RuntimeError("BOT_TOKEN не задан. Добавьте его в локальный файл .env.")
    if not TOKEN_ENCRYPTION_KEY:
        raise RuntimeError(
            "TOKEN_ENCRYPTION_KEY не задан в переменных окружения (пустой). "
            "Добавьте его в настройки окружения хостинга — не в файлы, которые пересобираются из Git."
        )
    if not _get_fernet():
        raise RuntimeError(
            "TOKEN_ENCRYPTION_KEY задан, но некорректен. Сгенерируйте Fernet-ключ командой "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\" "
            "и добавьте его в настройки окружения."
        )
    if not DEEPSEEK_API_KEY:
        logging.warning("DEEPSEEK_API_KEY пуст — генерация ответов ИИ будет недоступна.")

    logging.info(f"Vellio Bot {APP_VERSION} | База данных: {DATABASE_URL}")
    await init_db()
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.include_router(admin_router)
    dp.include_router(billing_router)
    dp.include_router(router)

    background_tasks = [
        asyncio.create_task(background_reviews_worker(bot), name="reviews-monitor"),
        asyncio.create_task(background_subscription_worker(bot), name="subscriptions-monitor"),
        asyncio.create_task(background_payment_worker(bot), name="payments-monitor"),
        asyncio.create_task(background_db_backup_worker(bot), name="db-backup"),
        asyncio.create_task(background_weekly_digest_worker(bot), name="weekly-digest"),
    ]
    logging.info("Start polling")
    try:
        await dp.start_polling(bot)
    finally:
        for task in background_tasks:
            task.cancel()
        await asyncio.gather(*background_tasks, return_exceptions=True)
        await bot.session.close()
        await close_http_session()


async def build_archive_catalog(user_id: int) -> tuple[str, InlineKeyboardMarkup]:
    shops = await get_user_shops(user_id, include_archived=True)
    archived = [shop for shop in shops if shop.is_archived]
    buttons = []
    for shop in archived:
        marketplace = "🔵 Ozon" if shop.marketplace == "ozon" else "🟣 WB"
        buttons.append([
            InlineKeyboardButton(text=f"↩️ {marketplace} {shorten(shop.name, 30)}", callback_data=f"unarchive_{shop.id}"),
            InlineKeyboardButton(text="🗑 Удалить", callback_data=f"delarch_{shop.id}"),
        ])
    buttons.append([InlineKeyboardButton(text="⬅️ К списку магазинов", callback_data="goto_shops_catalog")])
    text = (
        f"📦 <b>Архив магазинов ({len(archived)}):</b>\n"
        "Восстановите магазин или удалите его навсегда:"
    )
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


@router.callback_query(F.data == "shops_archive")
async def cb_shops_archive(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state is not None:
        await state.clear()
    text, kb = await build_archive_catalog(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("unarchive_"))
async def cb_unarchive(call: CallbackQuery):
    try:
        shop_id = int(call.data.replace("unarchive_", ""))
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    ok, msg = await unarchive_shop(call.from_user.id, shop_id)
    await safe_callback_answer(call, msg, show_alert=not ok)
    text, kb = await build_archive_catalog(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("delarch_"))
async def cb_del_archived(call: CallbackQuery):
    try:
        shop_id = int(call.data.replace("delarch_", ""))
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    deleted = await delete_shop(call.from_user.id, shop_id)
    if deleted:
        await stop_shop_worker(shop_id)
    await safe_callback_answer(call, "Магазин удалён." if deleted else "Магазин не найден", show_alert=not deleted)
    text, kb = await build_archive_catalog(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass


@router.callback_query(F.data.startswith("update_key_"))
async def cb_update_key(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.replace("update_key_", ""))
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден", show_alert=True)
        return
    await state.update_data(target_shop_id=shop_id)
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_manage_{shop_id}")]])
    if normalize_marketplace(shop.marketplace) == "ozon":
        await state.set_state(KeyUpdateStates.ozon_client_id)
        await call.message.answer("🔑 <b>Обновление ключа Ozon.</b>\n\nВведите новый Client ID:", reply_markup=cancel_kb)
    else:
        await state.set_state(KeyUpdateStates.wb_token)
        await call.message.answer("🔑 <b>Обновление токена Wildberries.</b>\n\nВведите новый API-токен:", reply_markup=cancel_kb)
    await safe_callback_answer(call)


@router.message(KeyUpdateStates.ozon_client_id, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_update_ozon_client_id(message: Message, state: FSMContext):
    client_id = (message.text or "").strip()
    if not is_valid_header_secret(client_id, max_len=200):
        await message.answer("❌ Введите корректный Client ID без пробелов, переносов строк и кириллицы (до 200 символов).")
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    await state.update_data(ozon_client_id=client_id)
    await state.set_state(KeyUpdateStates.ozon_api_key)
    cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_manage_{shop_id}")]]) if shop_id else None
    await message.answer("🔐 Введите новый API Key Ozon:", reply_markup=cancel_kb)


@router.message(KeyUpdateStates.ozon_api_key, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_update_ozon_api_key(message: Message, state: FSMContext):
    key = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not is_valid_header_secret(key, max_len=1000):
        await message.answer(
            "❌ API Key Ozon содержит недопустимые символы (пробелы, переносы строк или кириллицу). "
            "Скопируйте ключ целиком без лишнего текста."
        )
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    client_id = data.get("ozon_client_id")
    shop = await get_shop_by_id(shop_id, user_id=message.from_user.id) if shop_id else None
    if not shop:
        await state.clear()
        await message.answer("Магазин не найден. Начните заново.")
        return
    status_message = await message.answer("🔄 Проверяем новые ключи Ozon...")
    ok, error = await OzonClient(client_id=client_id, api_key=key).verify_credentials()
    if not ok:
        cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_manage_{shop_id}")]])
        await status_message.edit_text(f"❌ Ошибка валидации ключей Ozon: {escape(error)}", reply_markup=cancel_kb)
        return
    await update_shop(shop_id, user_id=message.from_user.id, ozon_client_id=client_id, ozon_api_key_enc=key)
    await clear_shop_product_cache(shop_id)
    await reset_shop_error_streak(shop_id)
    await state.clear()
    await status_message.edit_text("✅ Ключ Ozon обновлён!")
    await send_shop_view(message, shop_id, message.from_user.id)


@router.message(KeyUpdateStates.wb_token, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_update_wb_token(message: Message, state: FSMContext):
    token = (message.text or "").strip()
    try:
        await message.delete()
    except Exception:
        pass
    if not is_valid_header_secret(token, max_len=5000):
        await message.answer(
            "❌ API-токен Wildberries содержит недопустимые символы (пробелы, переносы строк или кириллицу). "
            "Скопируйте токен целиком без лишнего текста."
        )
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    shop = await get_shop_by_id(shop_id, user_id=message.from_user.id) if shop_id else None
    if not shop:
        await state.clear()
        await message.answer("Магазин не найден. Начните заново.")
        return
    status_message = await message.answer("🔄 Проверяем новый токен Wildberries...")
    ok, error = await WildberriesClient(api_token=token).verify_credentials()
    if not ok:
        cancel_kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_manage_{shop_id}")]])
        await status_message.edit_text(f"❌ Ошибка валидации токена WB: {escape(error)}", reply_markup=cancel_kb)
        return
    await update_shop(shop_id, user_id=message.from_user.id, wb_token_enc=token)
    await clear_shop_product_cache(shop_id)
    await reset_shop_error_streak(shop_id)
    await state.clear()
    await status_message.edit_text("✅ Токен WB обновлён!")
    await send_shop_view(message, shop_id, message.from_user.id)


@router.callback_query(F.data.startswith("toggle_cycle_notify_"))
async def cb_toggle_cycle_notify(call: CallbackQuery):
    try:
        shop_id = int(call.data.replace("toggle_cycle_notify_", ""))
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден", show_alert=True)
        return
    fresh = await update_shop(
        shop_id,
        user_id=call.from_user.id,
        notify_cycle_summary=not shop.notify_cycle_summary,
        all_caught_up_notified=False,
    )
    if not fresh:
        await safe_callback_answer(call, "Магазин не найден", show_alert=True)
        return
    await edit_shop_filters_view(call, fresh)
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("edit_skus_"))
async def cb_edit_ignored_skus(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await state.update_data(target_shop_id=shop_id)
    await state.set_state(EditSettingsStates.edit_ignored_skus)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_filters_{shop_id}")]])
    current = escape(shorten(getattr(shop, "ignored_skus", None) or "Нет", 300))
    await call.message.edit_text(
        f"🚫 <b>Чёрный список артикулов (SKU / nmId):</b>\n\n"
        f"Текущий список: <code>{current}</code>\n\n"
        "Введите артикулы через запятую или пробел — бот не будет отвечать на отзывы и вопросы по этим товарам.\n"
        "Отправьте <code>-</code>, чтобы очистить список.",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.message(EditSettingsStates.edit_ignored_skus, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_new_ignored_skus(message: Message, state: FSMContext):
    if message.text is None:
        await message.answer("Отправьте список артикулов текстом.")
        return
    data = await state.get_data()
    shop_id = data.get("target_shop_id")
    if not shop_id or not await get_shop_by_id(shop_id, user_id=message.from_user.id):
        await state.clear()
        await message.answer("Магазин не найден или недоступен.")
        return
    skus = "" if message.text.strip() == "-" else message.text.strip()
    if len(skus) > 2000:
        await message.answer("Список слишком длинный. Максимум 2000 символов.")
        return
    await update_shop(shop_id, user_id=message.from_user.id, ignored_skus=skus)
    await state.clear()
    await message.answer("✅ Список игнорируемых артикулов обновлён!")
    await send_shop_view(message, shop_id, message.from_user.id)


@router.callback_query(F.data.startswith("toggle_questions_"))
async def cb_toggle_questions(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    new_val = not bool(getattr(shop, "reply_questions", False))
    fresh = await update_shop(shop_id, user_id=call.from_user.id, reply_questions=new_val)
    if fresh:
        await edit_shop_filters_view(call, fresh)
    await safe_callback_answer(call, "Ответы на вопросы включены (через модерацию)" if new_val else "Ответы на вопросы выключены")


@router.callback_query(F.data.startswith("shop_stats_"))
async def cb_shop_stats(call: CallbackQuery):
    parts = call.data.split("_")
    try:
        shop_id = int(parts[2])
        days = int(parts[3]) if len(parts) > 3 else 30
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    stats = await get_shop_analytics(shop_id, days=days)
    period_label = {7: "7 дней", 30: "30 дней", 0: "всё время"}.get(days, f"{days} дн.")
    total_reviews = stats["review_count"]
    lines = [
        f"📊 <b>Статистика: {escape(shop.name)}</b> ({period_label})\n",
        f"💬 Ответов на отзывы: <b>{total_reviews}</b>",
        f"❓ Ответов на вопросы: <b>{stats['question_count']}</b>",
        f"⭐️ Средняя оценка: <b>{stats['avg_rating']}</b>\n",
        "<b>Разбивка по звёздам:</b>",
    ]
    for star in (5, 4, 3, 2, 1):
        cnt = stats["by_star"].get(star, 0)
        pct = round((cnt / total_reviews) * 100) if total_reviews else 0
        lines.append(f"  {star}⭐️ — <b>{cnt}</b> ({pct}%)")
    if stats["top_negative"]:
        lines.append("\n<b>⚠️ Топ товаров с негативом (1–3★):</b>")
        for pname, cnt in stats["top_negative"]:
            lines.append(f"  • {escape(shorten(pname, 62))} — <b>{cnt}</b>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="7 дн.", callback_data=f"shop_stats_{shop_id}_7"),
            InlineKeyboardButton(text="30 дн.", callback_data=f"shop_stats_{shop_id}_30"),
            InlineKeyboardButton(text="Всё время", callback_data=f"shop_stats_{shop_id}_0"),
        ],
        [InlineKeyboardButton(text="🧠 ИИ-дайджест за 7 дней", callback_data=f"weekly_digest_now_{shop_id}")],
        [InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data=f"shop_view_{shop_id}")],
    ])
    try:
        await call.message.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call)


_DIGEST_COOLDOWN: dict[int, float] = {}


@router.callback_query(F.data.startswith("toggle_weekly_report_"))
async def cb_toggle_weekly_report(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    new_val = not (getattr(shop, "weekly_report_enabled", True) is not False)
    fresh = await update_shop(shop_id, user_id=call.from_user.id, weekly_report_enabled=new_val)
    if fresh:
        await edit_shop_filters_view(call, fresh)
    await safe_callback_answer(
        call,
        "Еженедельный отчёт включён (ПН 10:00 МСК)" if new_val else "Еженедельный отчёт выключен",
    )


@router.callback_query(F.data.startswith("weekly_digest_now_"))
async def cb_weekly_digest_now(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    now_mono = time.monotonic()
    last_ts = _DIGEST_COOLDOWN.get(shop_id, 0.0)
    if now_mono - last_ts < 30.0:
        await safe_callback_answer(call, "Подождите немного перед повторным запросом дайджеста", show_alert=True)
        return
    _DIGEST_COOLDOWN[shop_id] = now_mono
    await safe_callback_answer(call, "⏳ Формирую ИИ-дайджест за 7 дней...")

    ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
    text = await generate_and_format_weekly_digest(shop, ai, days=7, allow_fallback=True)
    if text is None:
        await call.message.answer(
            f"ℹ️ За последние 7 дней в магазине «{escape(shop.name)}» ещё нет отвеченных отзывов для формирования дайджеста."
        )
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⬅️ К магазину", callback_data=f"shop_view_{shop.id}")],
    ])
    await call.message.answer(text, reply_markup=kb)


@router.callback_query(F.data.startswith("testai_menu_"))
async def cb_test_ai_menu(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден или недоступен", show_alert=True)
        return
    await state.clear()
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📥 На реальном отзыве (без публикации)", callback_data=f"testai_live_{shop_id}")],
        [InlineKeyboardButton(text="✍️ Ввести свой текст отзыва", callback_data=f"testai_custom_{shop_id}")],
        [InlineKeyboardButton(text="⬅️ Назад в настройки", callback_data=f"shop_view_{shop_id}")],
    ])
    await call.message.edit_text(
        f"🧪 <b>Проверка ИИ для «{escape(shop.name)}»</b>\n\n"
        "Бот сгенерирует черновик ответа с вашими текущими настройками (тон, подпись, доп. инструкции). "
        "<b>Квота не списывается, на маркетплейс ничего не публикуется.</b>",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("testai_live_"))
async def cb_test_ai_live(call: CallbackQuery):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    shop = await get_shop_by_id(shop_id, user_id=call.from_user.id)
    if not shop:
        await safe_callback_answer(call, "Магазин не найден", show_alert=True)
        return
    await safe_callback_answer(call, "⏳ Ищу отзыв и генерирую...")
    mp = normalize_marketplace(shop.marketplace)
    product_name = "наш товар"
    rating = 5
    review_text = ""
    try:
        if mp == "ozon":
            ozon = OzonClient(client_id=shop.ozon_client_id, api_key=get_decrypted_ozon_key(shop))
            data = await ozon.get_unprocessed_reviews(limit=20)
            reviews = data.get("reviews", []) or []
            if not reviews:
                await call.message.answer("ℹ️ На Ozon сейчас нет неотвеченных отзывов. Используйте «✍️ Ввести свой текст отзыва».")
                return
            r = reviews[0]
            rating = int(r.get("rating") or 5)
            review_text = (r.get("text") or "").strip()
            sku = r.get("sku")
            if sku is not None:
                try:
                    names = await ozon.get_product_names([int(sku)])
                    product_name = names.get(int(sku), "наш товар")
                except Exception:
                    pass
        else:
            wb = WildberriesClient(api_token=get_decrypted_wb_token(shop))
            feedbacks = await wb.get_unprocessed_feedbacks(take=10, skip=0)
            if not feedbacks:
                await call.message.answer("ℹ️ На Wildberries сейчас нет неотвеченных отзывов. Используйте «✍️ Ввести свой текст отзыва».")
                return
            fb = feedbacks[0]
            rating = int(fb.get("productValuation") or fb.get("valuation") or 5)
            review_text = format_wb_review_text(fb)
            product_name = (fb.get("productDetails") or {}).get("productName") or "наш товар"
    except Exception as exc:
        await call.message.answer(f"❌ Не удалось получить отзыв с маркетплейса: {escape(str(exc))}")
        return

    signature = resolve_shop_signature(shop)
    ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
    try:
        reply = await ai.generate_reply(
            brand_name=shop.name,
            product_name=product_name,
            rating=rating,
            review_text=effective_review_text(review_text, rating),
            tone_style=shop.tone_style or "standard",
            signature=signature,
            custom_instructions=shop.custom_instructions,
            marketplace=mp,
        )
    except AIGenerationError:
        await call.message.answer("❌ Не удалось сгенерировать тестовый ответ. Попробуйте позже.")
        return
    reply = limit_reply_length(reply, signature, AI_MAX_REPLY_LENGTH)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В настройки магазина", callback_data=f"shop_view_{shop_id}")]])
    await call.message.answer(
        f"🧪 <b>Тестовый ответ ИИ</b> (без публикации)\n\n"
        f"⭐️ Оценка: <b>{rating}⭐️</b> | Товар: <b>{escape(shorten(product_name, 60))}</b>\n"
        f"💬 <b>Отзыв:</b> <i>{escape(shorten(review_text or 'Без текста', 300))}</i>\n\n"
        f"🤖 <b>Ответ бота:</b>\n{escape(reply)}",
        reply_markup=kb,
    )


@router.callback_query(F.data.startswith("testai_custom_"))
async def cb_test_ai_custom(call: CallbackQuery, state: FSMContext):
    try:
        shop_id = int(call.data.rsplit("_", 1)[1])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден", show_alert=True)
        return
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=f"{s}⭐️", callback_data=f"testai_star_{shop_id}_{s}") for s in range(1, 6)],
        [InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_view_{shop_id}")],
    ])
    await call.message.edit_text("⭐️ <b>Выберите оценку для тестового отзыва:</b>", reply_markup=kb)
    await safe_callback_answer(call)


@router.callback_query(F.data.startswith("testai_star_"))
async def cb_test_ai_star(call: CallbackQuery, state: FSMContext):
    parts = call.data.split("_")
    try:
        shop_id, rating = int(parts[2]), int(parts[3])
    except (ValueError, IndexError):
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    if rating not in range(1, 6) or not await get_shop_by_id(shop_id, user_id=call.from_user.id):
        await safe_callback_answer(call, "Магазин не найден", show_alert=True)
        return
    await state.update_data(test_ai_shop_id=shop_id, test_ai_rating=rating)
    await state.set_state(TestAIStates.waiting_review_text)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data=f"shop_view_{shop_id}")]])
    await call.message.edit_text(
        f"✍️ Введите текст тестового отзыва (оценка <b>{rating}⭐️</b>)\n"
        "<i>(или отправьте <code>-</code> для теста оценки без текста)</i>:",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@router.message(TestAIStates.waiting_review_text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_test_ai_text(message: Message, state: FSMContext):
    data = await state.get_data()
    shop_id = data.get("test_ai_shop_id")
    rating = int(data.get("test_ai_rating") or 5)
    shop = await get_shop_by_id(shop_id, user_id=message.from_user.id) if shop_id else None
    if not shop:
        await state.clear()
        await message.answer("Магазин не найден.")
        return
    review_text = (message.text or "").strip()
    if not review_text:
        await message.answer("Отправьте текст отзыва.")
        return
    if len(review_text) > 3000:
        await message.answer("Текст отзыва слишком длинный (максимум 3000 символов).")
        return
    await state.clear()
    effective_text = effective_review_text("", rating) if review_text == "-" else review_text
    signature = resolve_shop_signature(shop)
    ai = DeepSeekReplyGenerator(api_key=DEEPSEEK_API_KEY)
    try:
        reply = await ai.generate_reply(
            brand_name=shop.name,
            product_name="тестовый товар",
            rating=rating,
            review_text=effective_text,
            tone_style=shop.tone_style or "standard",
            signature=signature,
            custom_instructions=shop.custom_instructions,
            marketplace=normalize_marketplace(shop.marketplace),
        )
    except AIGenerationError:
        await message.answer("❌ Не удалось сгенерировать тестовый ответ. Попробуйте позже.")
        return
    reply = limit_reply_length(reply, signature, AI_MAX_REPLY_LENGTH)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="⬅️ В настройки магазина", callback_data=f"shop_view_{shop_id}")]])
    await message.answer(
        f"🧪 <b>Тестовый ответ ИИ</b> ({rating}⭐️, без публикации)\n\n"
        f"🤖 <b>Ответ бота:</b>\n{escape(reply)}",
        reply_markup=kb,
    )


@router.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    await state.clear()
    is_admin = message.from_user.id in ADMIN_IDS
    await message.answer("❌ Текущее действие отменено.", reply_markup=get_main_menu_keyboard(is_admin))


@router.message(Command("help"))
async def cmd_help(message: Message, state: FSMContext):
    await state.clear()
    await show_faq(message)


@router.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    await state.clear()
    is_admin = message.from_user.id in ADMIN_IDS
    text, kb = await get_main_dashboard_view(message.from_user.id)
    await message.answer("🎛 Главное меню:", reply_markup=get_main_menu_keyboard(is_admin))
    await message.answer(text, reply_markup=kb)


@router.message(StateFilter("*"))
async def fallback_in_fsm(message: Message):
    await message.answer(
        "ℹ️ Вы сейчас в режиме ввода данных. Отправьте нужный текст или нажмите /cancel для отмены."
    )


@router.message()
async def fallback_unknown_message(message: Message):
    is_admin = message.from_user.id in ADMIN_IDS
    await message.answer(
        "Воспользуйтесь кнопками меню ниже (или командами /start, /help).",
        reply_markup=get_main_menu_keyboard(is_admin),
    )


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logging.info("Бот остановлен пользователем")
