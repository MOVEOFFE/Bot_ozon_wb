import sys
from datetime import datetime, timezone
from typing import Optional, Union

from aiogram import F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from admin_router import LEGACY_MENU_TEXTS, MENU_TEXTS
from database import (
    ADD_ON_PACKAGES,
    PLAN_RANK,
    TARIFFS,
    create_pending_payment,
    get_or_create_user,
    get_pending_payment_by_id,
    redeem_promo_code,
    update_user_email,
)
from states import EMAIL_RE, PaymentStates
from text_utils import escape, safe_callback_answer
from workers import _fulfill_or_cancel_payment
from yookassa_service import create_payment, get_payment_status

billing_router = Router()


def _bot_dep(name: str, default):
    bot_mod = sys.modules.get("bot")
    if bot_mod is not None and hasattr(bot_mod, name):
        return getattr(bot_mod, name)
    return default


def build_tariffs_text(plan: str) -> str:
    plan_name = "👑 Безлимит" if plan == "unlimited" else TARIFFS.get(plan, {}).get("name", plan.capitalize())
    text = (
        "💳 <b>Тарифы Vellio</b>\n\n"
        f"Ваш текущий тариф: <b>{escape(plan_name)}</b>\n\n"
        "<b>Ежемесячные подписки:</b>\n"
    )
    for code, t in TARIFFS.items():
        text += (
            f"• <b>{t['name']}</b> — {t['price']} ₽/мес: {t['slots']} слот(а), {t['replies']} ответов\n"
            f"  <i>{escape(t['desc'])}</i>\n"
        )
    text += "\n<b>Разовые пакеты ответов (не сгорают):</b>\n"
    for code, t in ADD_ON_PACKAGES.items():
        text += f"• <b>{t['name']}</b> — {t['price']} ₽: +{t['replies']} ответов\n"
    return text


def build_tariffs_keyboard() -> InlineKeyboardMarkup:
    rows = []
    plan_row = []
    for code, t in TARIFFS.items():
        plan_row.append(InlineKeyboardButton(text=f"{t['name']} • {t['price']} ₽", callback_data=f"pay_plan_{code}"))
        if len(plan_row) == 2:
            rows.append(plan_row)
            plan_row = []
    if plan_row:
        rows.append(plan_row)

    addon_row = []
    for code, t in ADD_ON_PACKAGES.items():
        addon_row.append(InlineKeyboardButton(text=f"+{t['replies']} отв. • {t['price']} ₽", callback_data=f"pay_addon_{code}"))
        if len(addon_row) == 2:
            rows.append(addon_row)
            addon_row = []
    if addon_row:
        rows.append(addon_row)

    rows.append([
        InlineKeyboardButton(text="🎟 Промокод", callback_data="promo_activate"),
        InlineKeyboardButton(text="⬅️ В профиль", callback_data="profile_view"),
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def show_tariffs(event: Union[Message, CallbackQuery]):
    user = await get_or_create_user(event.from_user.id)
    text = build_tariffs_text(user.plan)
    kb = build_tariffs_keyboard()
    if isinstance(event, CallbackQuery):
        try:
            await event.message.edit_text(text, reply_markup=kb)
        except TelegramBadRequest:
            await event.message.answer(text, reply_markup=kb)
        await safe_callback_answer(event)
    else:
        await event.answer(text, reply_markup=kb)


@billing_router.message(F.text == "💳 Тарифы")
async def nav_tariffs(message: Message, state: FSMContext):
    await state.clear()
    if getattr(message, "text", None) in LEGACY_MENU_TEXTS:
        kb_fn = _bot_dep("get_main_menu_keyboard", None)
        if kb_fn is not None:
            await message.answer("🔄 Меню обновлено:", reply_markup=kb_fn(message.from_user.id in config.ADMIN_IDS))
    await show_tariffs(message)


@billing_router.callback_query(F.data == "tariffs_menu")
async def cb_tariffs_menu(call: CallbackQuery, state: Optional[FSMContext] = None):
    if state is not None:
        await state.clear()
    await show_tariffs(call)


async def _send_payment_invoice(
    target_msg: Message,
    user_id: int,
    item_type: str,
    item_code: str,
    item_name: str,
    amount_rub: int,
    customer_email: Optional[str] = None,
) -> bool:
    create_fn = _bot_dep("create_payment", create_payment)
    payment = await create_fn(
        amount_rub,
        f"Vellio: {item_name}",
        {"item_type": item_type, "item_code": item_code},
        customer_email=customer_email,
    )
    if not payment or not payment.get("payment_url"):
        return False
    pending = await create_pending_payment(payment["payment_id"], user_id, item_type, item_code, amount_rub)
    kb = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="💳 Перейти к оплате", url=payment["payment_url"])],
        [InlineKeyboardButton(text="🔄 Я оплатил — проверить", callback_data=f"check_pay_{pending.id}")],
    ])
    receipt_line = (
        f"\n🧾 Чек 54-ФЗ будет отправлен на: <code>{escape(customer_email)}</code>\n"
        if config.YOOKASSA_SEND_RECEIPT and customer_email
        else "\n"
    )
    await target_msg.answer(
        f"💳 <b>Оплата «{escape(item_name)}»</b>\n\n"
        f"Сумма: <b>{amount_rub} ₽</b>{receipt_line}\n"
        "Нажмите кнопку и оплатите. После успешной оплаты подписка активируется автоматически (в течение минуты).",
        reply_markup=kb,
    )
    return True


async def start_payment(
    call: CallbackQuery,
    item_type: str,
    item_code: str,
    item_name: str,
    amount_rub: int,
    customer_email: Optional[str] = None,
):
    ok = await _send_payment_invoice(
        call.message,
        call.from_user.id,
        item_type,
        item_code,
        item_name,
        amount_rub,
        customer_email=customer_email,
    )
    if not ok:
        await safe_callback_answer(call, "Не удалось создать платёж. Попробуйте позже.", show_alert=True)
        return
    await safe_callback_answer(call)


@billing_router.callback_query(F.data.startswith("pay_plan_"))
async def cb_pay_plan(call: CallbackQuery, state: Optional[FSMContext] = None):
    code = call.data.replace("pay_plan_", "")
    t = TARIFFS.get(code)
    if not t:
        await safe_callback_answer(call, "Тариф не найден", show_alert=True)
        return
    user = await get_or_create_user(call.from_user.id)
    now_naive = datetime.now(timezone.utc).replace(tzinfo=None)
    sub_until = user.subscription_until.astimezone(timezone.utc).replace(tzinfo=None) if (user.subscription_until and user.subscription_until.tzinfo is not None) else user.subscription_until
    has_active = user.is_admin or user.plan == "unlimited" or (user.plan != "trial" and bool(sub_until and sub_until > now_naive))
    current_plan = "unlimited" if user.is_admin else user.plan
    if has_active and PLAN_RANK.get(current_plan, 0) > PLAN_RANK.get(code, 0):
        await safe_callback_answer(
            call,
            "У вас уже активен более высокий тариф. Докупите разовый пакет ответов или дождитесь окончания текущей подписки.",
            show_alert=True,
        )
        return
    customer_email = getattr(user, "email", None)
    if config.YOOKASSA_SEND_RECEIPT and not customer_email:
        if state is not None:
            await state.update_data(
                pending_pay_type="plan",
                pending_pay_code=code,
                pending_pay_name=t["name"],
                pending_pay_amount=t["price"],
            )
            await state.set_state(PaymentStates.waiting_email)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]])
        await call.message.answer(
            "🧾 <b>Введите e-mail для отправки электронного чека (54-ФЗ):</b>\n\n"
            "Мы сохраним адрес в вашем профиле для следующих покупок.",
            reply_markup=kb,
        )
        await safe_callback_answer(call)
        return
    await start_payment(call, "plan", code, t["name"], t["price"], customer_email=customer_email)


@billing_router.callback_query(F.data.startswith("pay_addon_"))
async def cb_pay_addon(call: CallbackQuery, state: Optional[FSMContext] = None):
    code = call.data.replace("pay_addon_", "")
    t = ADD_ON_PACKAGES.get(code)
    if not t:
        await safe_callback_answer(call, "Пакет не найден", show_alert=True)
        return
    user = await get_or_create_user(call.from_user.id)
    customer_email = getattr(user, "email", None)
    if config.YOOKASSA_SEND_RECEIPT and not customer_email:
        if state is not None:
            await state.update_data(
                pending_pay_type="addon",
                pending_pay_code=code,
                pending_pay_name=t["name"],
                pending_pay_amount=t["price"],
            )
            await state.set_state(PaymentStates.waiting_email)
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]])
        await call.message.answer(
            "🧾 <b>Введите e-mail для отправки электронного чека (54-ФЗ):</b>\n\n"
            "Мы сохраним адрес в вашем профиле для следующих покупок.",
            reply_markup=kb,
        )
        await safe_callback_answer(call)
        return
    await start_payment(call, "addon", code, t["name"], t["price"], customer_email=customer_email)


@billing_router.message(PaymentStates.waiting_email, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_payment_email(message: Message, state: FSMContext):
    raw_email = (message.text or "").strip()
    if not EMAIL_RE.match(raw_email) or len(raw_email) > 200:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]])
        await message.answer("❌ Введите корректный e-mail (например, <code>name@example.ru</code>):", reply_markup=kb)
        return
    await update_user_email(message.from_user.id, raw_email)
    data = await state.get_data()
    await state.clear()
    item_type = data.get("pending_pay_type")
    item_code = data.get("pending_pay_code")
    item_name = data.get("pending_pay_name")
    amount_rub = data.get("pending_pay_amount")
    if not item_type or not item_code or not item_name or not amount_rub:
        await message.answer("✅ E-mail для чеков сохранён!")
        return
    ok = await _send_payment_invoice(
        message,
        message.from_user.id,
        item_type,
        item_code,
        item_name,
        int(amount_rub),
        customer_email=raw_email,
    )
    if not ok:
        await message.answer("❌ Не удалось создать платёж. Попробуйте позже.")


@billing_router.callback_query(F.data == "edit_receipt_email")
async def cb_edit_receipt_email(call: CallbackQuery, state: FSMContext):
    await state.set_state(PaymentStates.editing_profile_email)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]])
    await call.message.answer(
        "✉️ <b>Введите e-mail для электронных чеков (54-ФЗ):</b>\n\n"
        "Отправьте <code>-</code>, чтобы очистить.",
        reply_markup=kb,
    )
    await safe_callback_answer(call)


@billing_router.message(PaymentStates.editing_profile_email, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_profile_email(message: Message, state: FSMContext):
    raw_email = (message.text or "").strip()
    if raw_email == "-":
        await update_user_email(message.from_user.id, None)
        await state.clear()
        await message.answer("✅ E-mail для чеков удалён.")
        return
    if not EMAIL_RE.match(raw_email) or len(raw_email) > 200:
        kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]])
        await message.answer("❌ Введите корректный e-mail (например, <code>name@example.ru</code>):", reply_markup=kb)
        return
    await update_user_email(message.from_user.id, raw_email)
    await state.clear()
    await message.answer(f"✅ E-mail для чеков сохранён: <code>{escape(raw_email)}</code>")


@billing_router.callback_query(F.data == "promo_activate")
async def cb_promo_activate(call: CallbackQuery, state: FSMContext):
    await state.set_state(PaymentStates.promo_code)
    kb = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text="❌ Отмена", callback_data="cancel_fsm")]])
    await call.message.answer("🎟 Введите промокод:", reply_markup=kb)
    await safe_callback_answer(call)


@billing_router.callback_query(F.data == "cancel_fsm")
async def cb_cancel_fsm(call: CallbackQuery, state: FSMContext):
    await state.clear()
    try:
        await call.message.edit_text("❌ Действие отменено.", reply_markup=None)
    except TelegramBadRequest:
        pass
    await safe_callback_answer(call, "Отменено")


@billing_router.message(PaymentStates.promo_code, ~F.text.startswith("/"), ~F.text.in_(MENU_TEXTS))
async def process_promo_code(message: Message, state: FSMContext):
    code = (message.text or "").strip()
    if not code:
        await message.answer("Введите промокод.")
        return
    if len(code) > 64:
        await message.answer("❌ Некорректный промокод.")
        return
    ok, err_msg, redeemed = await redeem_promo_code(code, message.from_user.id)
    await state.clear()
    if not ok or not redeemed:
        await message.answer(err_msg)
        return
    if redeemed.promo_type == "replies":
        await message.answer(f"🎉 Промокод активирован! Добавлено <b>{redeemed.value}</b> ответов.")
    else:
        plan_name = TARIFFS.get(redeemed.plan_code, {}).get("name", redeemed.plan_code or "тариф")
        days = redeemed.value or 30
        await message.answer(f"🎉 Промокод активирован! Тариф <b>{escape(plan_name)}</b> на <b>{days}</b> дней.")


@billing_router.callback_query(F.data.startswith("check_pay_"))
async def cb_check_payment(call: CallbackQuery):
    try:
        payment_row_id = int(call.data.replace("check_pay_", ""))
    except ValueError:
        await safe_callback_answer(call, "Некорректный запрос", show_alert=True)
        return
    payment = await get_pending_payment_by_id(payment_row_id)
    if not payment or payment.user_id != call.from_user.id:
        await safe_callback_answer(call, "Платёж не найден", show_alert=True)
        return
    if payment.status == "succeeded":
        await safe_callback_answer(call, "✅ Этот платёж уже успешно зачислен!", show_alert=True)
        return
    if payment.status == "canceled":
        await safe_callback_answer(call, "❌ Платёж отменён.", show_alert=True)
        return
    status_fn = _bot_dep("get_payment_status", get_payment_status)
    try:
        status_data = await status_fn(payment.payment_id)
    except Exception:
        status_data = None
    if not status_data:
        await safe_callback_answer(call, "Не удалось связаться с ЮKassa. Попробуйте через пару секунд.", show_alert=True)
        return
    outcome = await _fulfill_or_cancel_payment(getattr(call, "bot", None), payment, status_data, is_expired=False)
    if outcome in ("succeeded", "already"):
        try:
            await call.message.edit_text("🎉 <b>Оплата получена! Ваш тариф/пакет активирован.</b>", reply_markup=None)
        except TelegramBadRequest:
            pass
        await safe_callback_answer(call, "✅ Оплата подтверждена!", show_alert=True)
    elif outcome == "canceled":
        try:
            await call.message.edit_text("❌ <b>Платёж отменён.</b>", reply_markup=None)
        except TelegramBadRequest:
            pass
        await safe_callback_answer(call, "❌ Платёж отменён.", show_alert=True)
    else:
        await safe_callback_answer(call, "⏳ Оплата ещё не поступила. Завершите оплату и нажмите снова.", show_alert=True)
