import uuid
import base64
import logging
import aiohttp
from typing import Optional, Dict, Any

import config
from config import YOOKASSA_SHOP_ID, YOOKASSA_SECRET_KEY
from http_client import http_session

API_URL = "https://api.yookassa.ru/v3/payments"


def get_auth_headers() -> Dict[str, str]:
    credentials = f"{YOOKASSA_SHOP_ID}:{YOOKASSA_SECRET_KEY}"
    encoded = base64.b64encode(credentials.encode()).decode()
    return {
        "Authorization": f"Basic {encoded}",
        "Content-Type": "application/json",
    }


def build_receipt_payload(
    amount_rub: int,
    description: str,
    customer_email: str,
    vat_code: int = 1,
    tax_system_code: Optional[int] = None,
) -> Dict[str, Any]:
    receipt: Dict[str, Any] = {
        "customer": {"email": customer_email.strip()},
        "items": [
            {
                "description": description[:128],
                "quantity": "1.00",
                "amount": {"value": f"{amount_rub}.00", "currency": "RUB"},
                "vat_code": int(vat_code),
                "payment_mode": "full_payment",
                "payment_subject": "service",
            }
        ],
    }
    if tax_system_code is not None:
        receipt["tax_system_code"] = int(tax_system_code)
    return receipt


async def create_payment(
    amount_rub: int,
    description: str,
    metadata: dict,
    return_url: Optional[str] = None,
    customer_email: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        logging.error("YOOKASSA_SHOP_ID или YOOKASSA_SECRET_KEY не заданы в переменных окружения.")
        return None

    effective_return_url = (return_url or config.YOOKASSA_RETURN_URL or "https://t.me/vellio_bot").strip()
    idempotence_key = str(uuid.uuid4())
    headers = get_auth_headers()
    headers["Idempotence-Key"] = idempotence_key

    payload: Dict[str, Any] = {
        "amount": {
            "value": f"{amount_rub}.00",
            "currency": "RUB",
        },
        "confirmation": {
            "type": "redirect",
            "return_url": effective_return_url,
        },
        "capture": True,
        "description": description[:128],
        "metadata": metadata,
    }
    if config.YOOKASSA_SEND_RECEIPT:
        if not (customer_email or "").strip():
            logging.error("YOOKASSA_SEND_RECEIPT включён, но email покупателя не указан.")
            return None
        payload["receipt"] = build_receipt_payload(
            amount_rub,
            description,
            customer_email,
            vat_code=config.YOOKASSA_VAT_CODE,
            tax_system_code=config.YOOKASSA_TAX_SYSTEM_CODE,
        )

    try:
        async with http_session() as session:
            async with session.post(
                API_URL, json=payload, headers=headers, timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status in (200, 201):
                    data = await resp.json()
                    return {
                        "payment_id": data.get("id"),
                        "payment_url": data.get("confirmation", {}).get("confirmation_url"),
                        "status": data.get("status"),
                    }
                err_text = await resp.text()
                logging.error(f"Ошибка создания платежа ЮKassa ({resp.status}): {err_text[:300]}")
                return None
    except Exception as e:
        logging.error(f"Исключение при запросе к ЮKassa: {e}")
        return None


async def get_payment_status(payment_id: str) -> Optional[Dict[str, Any]]:
    if not YOOKASSA_SHOP_ID or not YOOKASSA_SECRET_KEY:
        return None

    headers = get_auth_headers()
    url = f"{API_URL}/{payment_id}"

    try:
        async with http_session() as session:
            async with session.get(
                url, headers=headers, timeout=aiohttp.ClientTimeout(total=10)
            ) as resp:
                if resp.status == 200:
                    return await resp.json()
                err_text = await resp.text()
                logging.error(f"Ошибка проверки статуса ЮKassa ({resp.status}): {err_text[:300]}")
                return None
    except Exception as e:
        logging.error(f"Ошибка проверки платежа {payment_id}: {e}")
        return None
