import re
from aiogram.fsm.state import State, StatesGroup

AGE_LABELS = {
    1: "1 день",
    3: "3 дня",
    7: "7 дней",
    14: "14 дней",
    30: "1 месяц",
    90: "3 месяца",
    180: "6 месяцев",
    0: "За все время",
}

TONE_LABELS = {
    "standard": "Нейтральный",
    "friendly": "Дружелюбный",
    "formal": "Деловой / Строгий",
    "grateful": "С благодарностью",
    "expert": "Экспертный",
}

EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")


class AddShopStates(StatesGroup):
    choose_marketplace = State()
    enter_name = State()
    ozon_client_id = State()
    ozon_api_key = State()
    wb_api_token = State()


class EditSettingsStates(StatesGroup):
    edit_signature = State()
    edit_stop_words = State()
    edit_ignored_skus = State()
    edit_instructions = State()


class EditPendingStates(StatesGroup):
    waiting_text = State()
    waiting_ai_hint = State()


class TestAIStates(StatesGroup):
    waiting_review_text = State()


class PaymentStates(StatesGroup):
    promo_code = State()
    waiting_email = State()
    editing_profile_email = State()


class KeyUpdateStates(StatesGroup):
    ozon_client_id = State()
    ozon_api_key = State()
    wb_token = State()
