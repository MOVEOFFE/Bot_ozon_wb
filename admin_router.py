import asyncio
import html
import os
import shutil
import tempfile
from datetime import datetime, timezone
from typing import Optional
from aiogram import Router, F, Bot
from aiogram.types import Message, CallbackQuery, InlineKeyboardMarkup, InlineKeyboardButton, FSInputFile
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.exceptions import TelegramForbiddenError, TelegramRetryAfter

from config import ADMIN_IDS, APP_VERSION
from sqlalchemy.exc import IntegrityError
from database import (
    add_extra_replies,
    get_admin_metrics,
    get_admin_user_details,
    get_finance_metrics,
    get_promo_codes_page,
    grant_subscription,
    get_all_user_ids,
    get_users_page,
    create_promo_code,
    create_consistent_db_backup,
    search_users,
    toggle_promo_code_active,
    PLAN_QUOTAS,
    TARIFFS,
)


def is_admin(user_id: int) -> bool:
    return user_id in ADMIN_IDS


admin_router = Router()
_broadcast_lock = asyncio.Lock()
PAGE_SIZE = 10
LEGACY_MENU_TEXTS = {"🎛 Главная панель", "🏪 Мои магазины", "💬 Ответы", "👤 Мой профиль", "❓ Помощь и FAQ", "💳 Тарифы"}
CURRENT_MENU_TEXTS = {"🏪 Магазины", "📥 Модерация и ответы", "👤 Профиль и тарифы", "❓ Помощь", "🛡 Супер-Админка"}
MENU_TEXTS = CURRENT_MENU_TEXTS | LEGACY_MENU_TEXTS


class AdminStates(StatesGroup):
    waiting_for_user_id = State()
    waiting_for_days = State()
    waiting_for_broadcast_text = State()
    waiting_for_promo_code = State()
    waiting_for_user_search = State()
    waiting_for_extra_replies = State()


def _build_admin_dashboard(metrics: dict) -> tuple[str, InlineKeyboardMarkup]:
    text = (
        "👑 <b>Панель супер-администратора Vellio</b>\n\n"
        f"👥 Всего пользователей: <b>{metrics['total_users']}</b>\n"
        f"🏪 Всего магазинов: <b>{metrics['total_shops']}</b>\n"
        f"🟢 Активных магазинов в работе: <b>{metrics['active_shops']}</b>\n"
        f"💬 Всего сгенерировано ответов: <b>{metrics['total_replies']}</b>\n"
        f"💰 Выручка (30 дн. / всего): <b>{metrics.get('revenue_30d', 0)} ₽ / {metrics.get('revenue_total', 0)} ₽</b>\n"
        f"🏷 Версия: <b>{APP_VERSION}</b>"
    )
    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="👥 Пользователи", callback_data="admin_users"),
                InlineKeyboardButton(text="🔍 Поиск клиента", callback_data="admin_search_user"),
            ],
            [
                InlineKeyboardButton(text="💰 Финансы и оплаты", callback_data="admin_finance"),
                InlineKeyboardButton(text="🎟 Промокоды", callback_data="admin_promos"),
            ],
            [
                InlineKeyboardButton(text="💳 Выдать подписку", callback_data="admin_grant_sub"),
                InlineKeyboardButton(text="📢 Рассылка", callback_data="admin_broadcast"),
            ],
            [
                InlineKeyboardButton(text="💾 Скачать бэкап БД", callback_data="admin_db_backup"),
                InlineKeyboardButton(text="🔄 Обновить метрики", callback_data="admin_refresh_metrics"),
            ],
            [InlineKeyboardButton(text="🔙 Режим селлера", callback_data="admin_to_seller")],
        ]
    )
    return text, kb


def _build_users_page(users, total, offset, shop_counts, linkable_ids):
    page = offset // PAGE_SIZE + 1
    total_pages = max(1, -(-total // PAGE_SIZE))
    lines = [f"👥 <b>Пользователи</b> ({total} чел.) — стр. {page}/{total_pages}\n"]
    for idx, u in enumerate(users, start=offset + 1):
        name = " ".join(p for p in (u.first_name, u.last_name) if p) or "—"
        uname = f"@{u.username}" if u.username else "—"
        shops = shop_counts.get(u.user_id, 0)
        if u.is_admin or u.plan == "unlimited":
            plan = "👑 Безлимит"
            quota = "∞"
        else:
            plan = (u.plan or "trial").capitalize()
            main_q = u.replies_quota_left or 0
            extra_q = u.extra_replies_balance or 0
            quota = f"{main_q}+{extra_q}" if extra_q > 0 else str(main_q)
        created = u.created_at.strftime("%d.%m.%Y") if u.created_at else "—"
        lines.append(
            f"{idx}. {html.escape(name)} ({html.escape(uname)})\n"
            f"   ID: <code>{u.user_id}</code> | 🏪 {shops} | {html.escape(plan)} ({quota}) | 📅 {created}"
        )
    text = "\n".join(lines)

    buttons = []
    for u in users:
        name = " ".join(p for p in (u.first_name, u.last_name) if p).strip()
        short_label = (f"@{u.username}" if u.username else name) or f"ID {u.user_id}"
        row = [InlineKeyboardButton(text=f"👤 {short_label[:24]}", callback_data=f"admin_user_card:{u.user_id}")]
        if u.username:
            row.append(InlineKeyboardButton(text="💬 Чат", url=f"https://t.me/{u.username}"))
        elif u.user_id in linkable_ids:
            row.append(InlineKeyboardButton(text="💬 Чат", url=f"tg://user?id={u.user_id}"))
        buttons.append(row)

    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"admin_users_page:{offset - PAGE_SIZE}"))
    if offset + PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"admin_users_page:{offset + PAGE_SIZE}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="🔍 Найти по ID / @username", callback_data="admin_search_user")])
    buttons.append([InlineKeyboardButton(text="🔙 В админку", callback_data="admin_refresh_metrics")])
    return text, InlineKeyboardMarkup(inline_keyboard=buttons)


async def _linkable_user_ids(bot: Bot, users) -> set:
    linkable = set()
    for u in users:
        if u.username:
            continue
        try:
            chat = await bot.get_chat(u.user_id)
            if getattr(chat, "has_private_forwards", True) is False:
                linkable.add(u.user_id)
        except Exception:
            continue
    return linkable


@admin_router.message(F.text == "🛡 Супер-Админка")
async def btn_admin_panel(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    await state.clear()
    metrics = await get_admin_metrics()
    text, kb = _build_admin_dashboard(metrics)
    await message.answer(text, reply_markup=kb, parse_mode="HTML")


@admin_router.callback_query(F.data == "admin_users")
async def cb_admin_users(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    users, total, counts = await get_users_page(0, PAGE_SIZE)
    linkable = await _linkable_user_ids(bot, users)
    text, kb = _build_users_page(users, total, 0, counts, linkable)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_users_page:"))
async def cb_admin_users_page(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        offset = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer()
        return
    users, total, counts = await get_users_page(offset, PAGE_SIZE)
    linkable = await _linkable_user_ids(bot, users)
    text, kb = _build_users_page(users, total, offset, counts, linkable)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.answer()
    await call.answer()


@admin_router.callback_query(F.data == "admin_refresh_metrics")
async def cb_refresh_admin_metrics(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    metrics = await get_admin_metrics()
    text, kb = _build_admin_dashboard(metrics)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        await call.answer("Метрики обновлены")
    except Exception:
        await call.answer()


@admin_router.callback_query(F.data == "admin_db_backup")
async def cb_admin_db_backup(call: CallbackQuery, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await call.answer("Создаю бэкап...")
    tmp_dir = tempfile.mkdtemp(prefix="vellio_backup_")
    dest = os.path.join(
        tmp_dir,
        f"vellio_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_utc.db",
    )
    try:
        await create_consistent_db_backup(dest)
        await bot.send_document(call.from_user.id, FSInputFile(dest))
    except Exception as exc:
        await call.message.answer(f"❌ Не удалось создать бэкап: {exc}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@admin_router.callback_query(F.data == "admin_to_seller")
async def cb_admin_to_seller(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.clear()
    from bot import get_main_dashboard_view

    text, kb = await get_main_dashboard_view(call.from_user.id)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await call.answer("Переключено в режим селлера")


@admin_router.callback_query(F.data == "admin_grant_sub")
async def cb_admin_grant_sub(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.set_state(AdminStates.waiting_for_user_id)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_refresh_metrics")]]
    )
    await call.message.edit_text(
        "👤 Введите Telegram ID пользователя для выдачи подписки:", reply_markup=kb
    )
    await call.answer()


@admin_router.message(AdminStates.waiting_for_user_id, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_admin_user_id(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    raw_id = (message.text or "").strip()
    if not raw_id.isdigit():
        await message.answer("❌ Введите корректный числовой ID:")
        return

    target_id = int(raw_id)
    await state.update_data(target_user_id=target_id)
    await state.set_state(AdminStates.waiting_for_days)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="Старт (1 маг)", callback_data="admin_plan_start"),
                InlineKeyboardButton(text="Базовый (2 маг)", callback_data="admin_plan_basic"),
            ],
            [
                InlineKeyboardButton(text="Бизнес (4 маг)", callback_data="admin_plan_business"),
                InlineKeyboardButton(text="PRO (8 маг)", callback_data="admin_plan_pro"),
            ],
            [InlineKeyboardButton(text="Безлимит", callback_data="admin_plan_unlimited")],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_refresh_metrics")],
        ]
    )
    await message.answer(
        f"📦 Выберите тариф для пользователя <code>{target_id}</code>:",
        reply_markup=kb,
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data.startswith("admin_plan_"))
async def cb_admin_choose_plan(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    plan = call.data.replace("admin_plan_", "")
    await state.update_data(selected_plan=plan)
    await state.set_state(AdminStates.waiting_for_days)

    kb = InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="30 дней", callback_data="admin_days_30"),
                InlineKeyboardButton(text="90 дней", callback_data="admin_days_90"),
            ],
            [InlineKeyboardButton(text="365 дней", callback_data="admin_days_365")],
            [InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_refresh_metrics")],
        ]
    )
    await call.message.edit_text(
        f"⏳ Выберите срок действия для тарифа <b>{html.escape(plan.upper())}</b>:",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_days_"))
async def cb_admin_choose_days(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        days = int(call.data.replace("admin_days_", ""))
    except ValueError:
        await call.answer()
        return
    data = await state.get_data()
    target_id = data.get("target_user_id")
    plan = data.get("selected_plan", "start")
    await state.clear()

    if not target_id:
        await call.message.edit_text("❌ Не выбран пользователь. Попробуйте снова.")
        await call.answer()
        return

    success = await grant_subscription(target_id, plan, days)
    if success:
        try:
            await bot.send_message(
                target_id,
                f"🎉 <b>Ваша подписка успешно обновлена!</b>\n\n"
                f"📦 Тариф: <b>{html.escape(plan.upper())}</b>\n"
                f"⏳ Срок: <b>{days} дней</b>\n\n"
                "Приятной работы с Vellio!",
                parse_mode="HTML",
            )
        except Exception:
            pass
        await call.message.edit_text(
            f"✅ Пользователю <code>{target_id}</code> успешно начислен тариф "
            f"<b>{html.escape(plan.upper())}</b> на <b>{days}</b> дней.",
            parse_mode="HTML",
        )
    else:
        await call.message.edit_text("❌ Ошибка: пользователь не найден в базе данных.")
    await call.answer()


@admin_router.callback_query(F.data == "admin_broadcast")
async def cb_admin_broadcast(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.set_state(AdminStates.waiting_for_broadcast_text)
    kb = InlineKeyboardMarkup(
        inline_keyboard=[[InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_refresh_metrics")]]
    )
    await call.message.edit_text(
        "📢 Отправьте текст для рассылки всем пользователям бота:", reply_markup=kb
    )
    await call.answer()


@admin_router.message(AdminStates.waiting_for_broadcast_text, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_admin_broadcast(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    broadcast_text = (message.text or "").strip()
    if not broadcast_text:
        await message.answer("❌ Отправьте текстовое сообщение для рассылки.")
        return

    await state.clear()

    user_ids = await get_all_user_ids()
    sent_count = 0
    error_count = 0

    progress_msg = await message.answer(f"⏳ Отправка сообщений (всего {len(user_ids)})...")
    safe_text = html.escape(broadcast_text)

    async with _broadcast_lock:
        for uid in user_ids:
            try:
                await bot.send_message(uid, safe_text, parse_mode="HTML")
                sent_count += 1
            except TelegramRetryAfter as exc:
                await asyncio.sleep(exc.retry_after)
                try:
                    await bot.send_message(uid, safe_text, parse_mode="HTML")
                    sent_count += 1
                except Exception:
                    error_count += 1
            except TelegramForbiddenError:
                error_count += 1
            except asyncio.CancelledError:
                raise
            except Exception:
                error_count += 1
            await asyncio.sleep(0.05)

    suffix = f", ошибок: <b>{error_count}</b>" if error_count else ""
    await progress_msg.edit_text(
        f"✅ Рассылка завершена! Доставлено: <b>{sent_count}/{len(user_ids)}</b> пользователям{suffix}.",
        parse_mode="HTML",
    )


@admin_router.callback_query(F.data == "admin_create_promo")
async def cb_admin_create_promo(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.set_state(AdminStates.waiting_for_promo_code)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_refresh_metrics")]
    ])
    await call.message.edit_text(
        "🎟 <b>Создать промокод</b>\n\n"
        "Введите одной строкой через пробел:\n"
        "<code>КОД тип значение [ЛИМИТ]</code>\n\n"
        "• тип <code>plan</code> → <code>КОД plan ТАРИФ ДНИ [ЛИМИТ]</code>, напр. <code>MYCODE plan pro 30 100</code>\n"
        "• тип <code>replies</code> → <code>КОД replies ЧИСЛО [ЛИМИТ]</code>, напр. <code>BONUS replies 100 50</code>\n\n"
        "ЛИМИТ — максимум активаций на разных пользователей (по умолчанию 1; 0 = без лимита).",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await call.answer()


@admin_router.message(AdminStates.waiting_for_promo_code, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_admin_promo_code(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    parts = (message.text or "").split()
    if len(parts) < 3:
        await message.answer("Неверный формат. Введите: КОД тип значение [ЛИМИТ] (например: MYCODE plan pro 30 100).")
        return
    code = parts[0]
    promo_type = parts[1].lower()
    if promo_type == "plan":
        if len(parts) < 4:
            await message.answer("Для plan укажите: КОД plan ТАРИФ ДНИ [ЛИМИТ] (например: MYCODE plan pro 30 100).")
            return
        plan_code_val = parts[2].lower()
        if plan_code_val not in PLAN_QUOTAS:
            await message.answer(f"Неизвестный тариф «{html.escape(plan_code_val)}». Доступны: {', '.join(PLAN_QUOTAS)}.")
            return
        try:
            value = int(parts[3])
        except ValueError:
            await message.answer("Дни должны быть числом.")
            return
        if value <= 0:
            await message.answer("Дни должны быть положительным числом.")
            return
        tail_index = 4
    elif promo_type == "replies":
        try:
            value = int(parts[2])
        except ValueError:
            await message.answer("Число ответов должно быть числом.")
            return
        if value <= 0:
            await message.answer("Число ответов должно быть положительным.")
            return
        plan_code_val = None
        tail_index = 3
    else:
        await message.answer("Тип должен быть plan или replies.")
        return

    max_uses = 1
    if len(parts) > tail_index:
        try:
            max_uses = int(parts[tail_index])
        except ValueError:
            await message.answer("Лимит использований должен быть числом.")
            return
        if max_uses < 0:
            await message.answer("Лимит использований не может быть отрицательным (0 = без лимита).")
            return

    try:
        await create_promo_code(code, promo_type, plan_code_val, value, max_uses)
    except IntegrityError:
        await state.clear()
        await message.answer(f"❌ Промокод <code>{html.escape(code.upper())}</code> уже существует.")
        return
    await state.clear()
    limit_label = f" (лимит: {max_uses})" if max_uses else " (без лимита)"
    await message.answer(f"✅ Промокод <code>{html.escape(code.upper())}</code> создан{limit_label}.")


def _build_admin_user_card(details: dict) -> tuple[str, InlineKeyboardMarkup]:
    u = details["user"]
    shops = details["shops"]
    reply_counts = details["reply_counts"]
    name = " ".join(p for p in (u.first_name, u.last_name) if p).strip() or "—"
    uname = f"@{u.username}" if u.username else "—"
    created = u.created_at.strftime("%d.%m.%Y") if u.created_at else "—"
    sub_until = u.subscription_until.strftime("%d.%m.%Y %H:%M UTC") if u.subscription_until else "—"
    if u.is_admin or u.plan == "unlimited":
        quota_str = "∞"
    else:
        quota_str = f"{u.replies_quota_left or 0} + {u.extra_replies_balance or 0} доп."
    lines = [
        f"👤 <b>Карточка клиента</b> <code>{u.user_id}</code>",
        f"Имя: <b>{html.escape(name)}</b> ({html.escape(uname)})",
        f"E-mail (чеки): <code>{html.escape(getattr(u, 'email', None) or '—')}</code>",
        f"Регистрация: <b>{created}</b>",
        f"Тариф: <b>{html.escape((u.plan or 'trial').upper())}</b> (до {sub_until})",
        f"Квота: <b>{quota_str}</b>",
        f"Оплаты: <b>{details['paid_total']} ₽</b> ({details['paid_count']} шт.) | Модерация: <b>{details['pending_moderation']}</b>",
        "",
        f"<b>Магазины ({len(shops)}):</b>",
    ]
    if not shops:
        lines.append("  — нет подключённых магазинов")
    for s in shops[:10]:
        mp = "🔵 Ozon" if s.marketplace == "ozon" else "🟣 WB"
        st = "📦 Архив" if s.is_archived else ("🟢 В работе" if s.is_running else "🔴 Пауза")
        cnt = reply_counts.get(s.id, 0)
        lines.append(f"  • {mp} <b>{html.escape(s.name)}</b>: {st} | 💬 {cnt}")
        if s.last_error_text:
            lines.append(f"    ⚠️ <i>{html.escape(s.last_error_text[:90])}</i>")

    rows = [
        [
            InlineKeyboardButton(text="💳 Выдать тариф", callback_data=f"admin_card_sub:{u.user_id}"),
            InlineKeyboardButton(text="🎁 Начислить ответы", callback_data=f"admin_card_replies:{u.user_id}"),
        ],
    ]
    if u.username:
        rows.append([InlineKeyboardButton(text=f"💬 Открыть чат (@{u.username})", url=f"https://t.me/{u.username}")])
    rows.append([InlineKeyboardButton(text="🔄 Обновить карточку", callback_data=f"admin_user_card:{u.user_id}")])
    rows.append([
        InlineKeyboardButton(text="👥 К списку", callback_data="admin_users"),
        InlineKeyboardButton(text="🔙 В админку", callback_data="admin_refresh_metrics"),
    ])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=rows)


@admin_router.callback_query(F.data == "admin_search_user")
async def cb_admin_search_user(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    await state.set_state(AdminStates.waiting_for_user_search)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="🔙 Отмена", callback_data="admin_refresh_metrics")]])
    await call.message.edit_text("🔍 Введите Telegram ID, <code>@username</code> или имя клиента:", reply_markup=kb, parse_mode="HTML")
    await call.answer()


@admin_router.message(AdminStates.waiting_for_user_search, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_admin_user_search(message: Message, state: FSMContext):
    if not is_admin(message.from_user.id):
        return
    query = (message.text or "").strip()
    matches = await search_users(query, limit=10)
    await state.clear()
    if not matches:
        kb = InlineKeyboardMarkup(inline_keyboard=[
            [InlineKeyboardButton(text="🔍 Новый поиск", callback_data="admin_search_user")],
            [InlineKeyboardButton(text="🔙 В админку", callback_data="admin_refresh_metrics")],
        ])
        await message.answer("❌ Пользователи по этому запросу не найдены.", reply_markup=kb)
        return
    if len(matches) == 1:
        details = await get_admin_user_details(matches[0].user_id)
        if details:
            text, kb = _build_admin_user_card(details)
            await message.answer(text, reply_markup=kb, parse_mode="HTML")
            return
    buttons = []
    for u in matches:
        name = " ".join(p for p in (u.first_name, u.last_name) if p).strip() or "Без имени"
        uname = f"@{u.username}" if u.username else f"ID {u.user_id}"
        buttons.append([InlineKeyboardButton(text=f"👤 {name} ({uname})", callback_data=f"admin_user_card:{u.user_id}")])
    buttons.append([InlineKeyboardButton(text="🔙 В админку", callback_data="admin_refresh_metrics")])
    await message.answer(f"🔍 Найдено пользователей: <b>{len(matches)}</b>", reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons), parse_mode="HTML")


@admin_router.callback_query(F.data.startswith("admin_user_card:"))
async def cb_admin_user_card(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        target_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer()
        return
    await state.clear()
    details = await get_admin_user_details(target_id)
    if not details:
        await call.answer("Пользователь не найден", show_alert=True)
        return
    text, kb = _build_admin_user_card(details)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_card_sub:"))
async def cb_admin_card_sub(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        target_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer()
        return
    await state.update_data(target_user_id=target_id)
    await state.set_state(AdminStates.waiting_for_days)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="Старт (1 маг)", callback_data="admin_plan_start"), InlineKeyboardButton(text="Базовый (2 маг)", callback_data="admin_plan_basic")],
        [InlineKeyboardButton(text="Бизнес (4 маг)", callback_data="admin_plan_business"), InlineKeyboardButton(text="PRO (8 маг)", callback_data="admin_plan_pro")],
        [InlineKeyboardButton(text="Безлимит", callback_data="admin_plan_unlimited")],
        [InlineKeyboardButton(text="🔙 Назад к карточке", callback_data=f"admin_user_card:{target_id}")],
    ])
    await call.message.edit_text(f"📦 Выберите тариф для пользователя <code>{target_id}</code>:", reply_markup=kb, parse_mode="HTML")
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_card_replies:"))
async def cb_admin_card_replies(call: CallbackQuery, state: FSMContext):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        target_id = int(call.data.split(":", 1)[1])
    except ValueError:
        await call.answer()
        return
    await state.update_data(target_user_id=target_id)
    await state.set_state(AdminStates.waiting_for_extra_replies)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [
            InlineKeyboardButton(text="+50", callback_data=f"admin_give_replies:{target_id}:50"),
            InlineKeyboardButton(text="+150", callback_data=f"admin_give_replies:{target_id}:150"),
            InlineKeyboardButton(text="+350", callback_data=f"admin_give_replies:{target_id}:350"),
            InlineKeyboardButton(text="+800", callback_data=f"admin_give_replies:{target_id}:800"),
        ],
        [InlineKeyboardButton(text="🔙 Назад к карточке", callback_data=f"admin_user_card:{target_id}")],
    ])
    await call.message.edit_text(
        f"🎁 Выберите количество доп. ответов для <code>{target_id}</code> или отправьте число текстом:",
        reply_markup=kb,
        parse_mode="HTML",
    )
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_give_replies:"))
async def cb_admin_give_replies(call: CallbackQuery, state: FSMContext, bot: Bot):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    parts = call.data.split(":")
    try:
        target_id, amount = int(parts[1]), int(parts[2])
    except (ValueError, IndexError):
        await call.answer()
        return
    await state.clear()
    await add_extra_replies(target_id, amount)
    try:
        await bot.send_message(target_id, f"🎁 Администратор начислил вам <b>+{amount}</b> дополнительных ответов!", parse_mode="HTML")
    except Exception:
        pass
    details = await get_admin_user_details(target_id)
    if details:
        text, kb = _build_admin_user_card(details)
        try:
            await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
        except Exception:
            pass
    await call.answer(f"Начислено +{amount} ответов")


@admin_router.message(AdminStates.waiting_for_extra_replies, F.text, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_admin_extra_replies(message: Message, state: FSMContext, bot: Bot):
    if not is_admin(message.from_user.id):
        return
    raw = (message.text or "").strip()
    if not raw.isdigit() or int(raw) <= 0:
        await message.answer("❌ Введите положительное целое число ответов:")
        return
    amount = int(raw)
    data = await state.get_data()
    target_id = data.get("target_user_id")
    await state.clear()
    if not target_id:
        await message.answer("❌ Не выбран пользователь.")
        return
    await add_extra_replies(target_id, amount)
    try:
        await bot.send_message(target_id, f"🎁 Администратор начислил вам <b>+{amount}</b> дополнительных ответов!", parse_mode="HTML")
    except Exception:
        pass
    details = await get_admin_user_details(target_id)
    if details:
        text, kb = _build_admin_user_card(details)
        await message.answer(f"✅ Начислено <b>+{amount}</b> ответов.\n\n" + text, reply_markup=kb, parse_mode="HTML")
    else:
        await message.answer(f"✅ Пользователю <code>{target_id}</code> начислено <b>+{amount}</b> ответов.", parse_mode="HTML")


@admin_router.callback_query(F.data == "admin_finance")
async def cb_admin_finance(call: CallbackQuery, state: Optional[FSMContext] = None):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    if state is not None:
        await state.clear()
    fin = await get_finance_metrics()
    lines = [
        "💰 <b>Финансы и оплаты ЮKassa</b>\n",
        f"• За 24 часа: <b>{fin['today_rub']} ₽</b> ({fin['today_count']} шт.)",
        f"• За 7 дней: <b>{fin['week_rub']} ₽</b> ({fin['week_count']} шт.)",
        f"• За 30 дней: <b>{fin['month_rub']} ₽</b> ({fin['month_count']} шт.)",
        f"• Всего: <b>{fin['total_rub']} ₽</b> ({fin['total_count']} шт.)",
        f"• Ожидают оплаты (pending): <b>{fin['pending_count']}</b>\n",
        "<b>Платные подписки (активные):</b>",
    ]
    for code, t in TARIFFS.items():
        lines.append(f"  • {t['name']}: <b>{fin['plan_counts'].get(code, 0)}</b>")
    if fin["recent_succeeded"]:
        lines.append("\n<b>Последние оплаты:</b>")
        for p in fin["recent_succeeded"][:7]:
            dt = p.created_at.strftime("%d.%m %H:%M") if p.created_at else "—"
            lines.append(f"  • {dt} — <code>{p.user_id}</code> — {html.escape(p.item_code)} — <b>{p.amount} ₽</b>")
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="🔄 Обновить", callback_data="admin_finance")],
        [InlineKeyboardButton(text="🔙 В админку", callback_data="admin_refresh_metrics")],
    ])
    try:
        await call.message.edit_text("\n".join(lines), reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer("\n".join(lines), reply_markup=kb, parse_mode="HTML")
    await call.answer()


def _build_promos_page(promos, total: int, offset: int) -> tuple[str, InlineKeyboardMarkup]:
    page = offset // PAGE_SIZE + 1
    total_pages = max(1, -(-total // PAGE_SIZE))
    lines = [f"🎟 <b>Промокоды</b> ({total} шт.) — стр. {page}/{total_pages}\n"]
    buttons = []
    if not promos:
        lines.append("Промокодов пока нет.")
    for p in promos:
        st = "🟢" if p.is_active else "🔴"
        limit_str = str(p.max_uses) if p.max_uses else "∞"
        if p.promo_type == "replies":
            reward = f"+{p.value} отв."
        else:
            reward = f"Тариф {(p.plan_code or '').upper()} на {p.value} дн."
        lines.append(f"{st} <code>{html.escape(p.code)}</code> — {reward} | <b>{p.used_count}/{limit_str}</b>")
        toggle_lbl = f"⏸ Выкл {p.code}" if p.is_active else f"▶️ Вкл {p.code}"
        buttons.append([InlineKeyboardButton(text=toggle_lbl, callback_data=f"admin_promo_toggle:{p.id}:{offset}")])
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton(text="⬅️ Назад", callback_data=f"admin_promos_page:{max(0, offset - PAGE_SIZE)}"))
    if offset + PAGE_SIZE < total:
        nav.append(InlineKeyboardButton(text="Вперёд ➡️", callback_data=f"admin_promos_page:{offset + PAGE_SIZE}"))
    if nav:
        buttons.append(nav)
    buttons.append([InlineKeyboardButton(text="➕ Создать промокод", callback_data="admin_create_promo")])
    buttons.append([InlineKeyboardButton(text="🔙 В админку", callback_data="admin_refresh_metrics")])
    return "\n".join(lines), InlineKeyboardMarkup(inline_keyboard=buttons)


@admin_router.callback_query(F.data == "admin_promos")
async def cb_admin_promos(call: CallbackQuery, state: Optional[FSMContext] = None):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    if state is not None:
        await state.clear()
    promos, total = await get_promo_codes_page(0, PAGE_SIZE)
    text, kb = _build_promos_page(promos, total, 0)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        await call.message.answer(text, reply_markup=kb, parse_mode="HTML")
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_promos_page:"))
async def cb_admin_promos_page(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    try:
        offset = max(0, int(call.data.split(":", 1)[1]))
    except ValueError:
        await call.answer()
        return
    promos, total = await get_promo_codes_page(offset, PAGE_SIZE)
    text, kb = _build_promos_page(promos, total, offset)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await call.answer()


@admin_router.callback_query(F.data.startswith("admin_promo_toggle:"))
async def cb_admin_promo_toggle(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer()
        return
    parts = call.data.split(":")
    try:
        promo_id, offset = int(parts[1]), int(parts[2])
    except (ValueError, IndexError):
        await call.answer()
        return
    promo = await toggle_promo_code_active(promo_id)
    if not promo:
        await call.answer("Промокод не найден", show_alert=True)
        return
    promos, total = await get_promo_codes_page(offset, PAGE_SIZE)
    text, kb = _build_promos_page(promos, total, offset)
    try:
        await call.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    except Exception:
        pass
    await call.answer("Промокод включён" if promo.is_active else "Промокод выключен")
