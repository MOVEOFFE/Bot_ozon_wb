import asyncio
import hashlib
import time
from typing import List, Dict, Any, Tuple, Optional
import aiohttp

from http_client import http_session


class WBAPIError(Exception):
    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.status_code = status_code


class WildberriesClient:
    BASE_URL = "https://feedbacks-api.wildberries.ru"
    CONTENT_BASE_URL = "https://content-api.wildberries.ru"
    MIN_REQUEST_INTERVAL: float = 1.0
    _last_request_time: Dict[Tuple[int, str], float] = {}
    _locks: Dict[Tuple[int, str], asyncio.Lock] = {}

    def __init__(self, api_token: str):
        self.api_token = api_token.strip()
        self.headers = {
            "Authorization": self.api_token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _throttle_key(self) -> Tuple[int, str]:
        loop_id = id(asyncio.get_running_loop())
        token_hash = hashlib.sha256(self.api_token.encode()).hexdigest()
        return (loop_id, token_hash)

    @classmethod
    def _get_lock(cls, key: Tuple[int, str]) -> asyncio.Lock:
        lock = cls._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            cls._locks[key] = lock
        return lock

    async def _rate_limit_throttle(self):
        key = self._throttle_key()
        lock = self._get_lock(key)
        async with lock:
            elapsed = time.monotonic() - WildberriesClient._last_request_time.get(key, 0.0)
            if elapsed < self.MIN_REQUEST_INTERVAL:
                await asyncio.sleep(self.MIN_REQUEST_INTERVAL - elapsed)
            WildberriesClient._last_request_time[key] = time.monotonic()

    async def verify_credentials(self) -> Tuple[bool, str]:
        await self._rate_limit_throttle()
        url = f"{self.BASE_URL}/api/v1/feedbacks/count-unanswered"
        try:
            async with http_session() as session:
                async with session.get(
                    url, headers=self.headers, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status == 200:
                        return True, "Успешное подключение к Wildberries"
                    if resp.status == 401:
                        return False, "Неверный API-токен WB."
                    if resp.status == 403:
                        return False, "У токена WB нет доступа к отзывам (403). Создайте токен с категорией «Вопросы и отзывы»."
                    if resp.status == 429:
                        WildberriesClient._last_request_time[self._throttle_key()] = time.monotonic() + 5.0
                        return False, "Превышен лимит запросов Wildberries (429)."
                    text = await resp.text()
                    return False, f"Ошибка WB ({resp.status}): {text[:150]}"
        except Exception as e:
            return False, f"Сетевая ошибка WB: {e}"

    async def get_unprocessed_feedbacks(self, take: int = 100, skip: int = 0) -> List[Dict[str, Any]]:
        await self._rate_limit_throttle()
        url = f"{self.BASE_URL}/api/v1/feedbacks"
        params = {
            "isAnswered": "false",
            "take": max(1, min(take, 5000)),
            "skip": max(0, skip),
            "order": "dateDesc",
        }

        async with http_session() as session:
            async with session.get(
                url, headers=self.headers, params=params, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    WildberriesClient._last_request_time[self._throttle_key()] = time.monotonic() + 5.0
                    raise WBAPIError("Лимит запросов WB превышен (429)", status_code=429)

                if resp.status != 200:
                    text = await resp.text()
                    raise WBAPIError(
                        f"Ошибка получения отзывов WB ({resp.status}): {text[:200]}",
                        status_code=resp.status,
                    )

                data = await resp.json()
                data_block = data.get("data", {})
                if isinstance(data_block, dict):
                    return data_block.get("feedbacks", [])
                return []

    async def publish_reply(self, feedback_id: str, text: str):
        """
        Публикация ответа на отзыв Wildberries.
        Эндпоинт по документации WB: POST https://feedbacks-api.wildberries.ru/api/v1/feedbacks/answer
        """
        await self._rate_limit_throttle()
        url = f"{self.BASE_URL}/api/v1/feedbacks/answer"
        payload = {
            "id": str(feedback_id).strip(),
            "text": text.strip(),
        }

        async with http_session() as session:
            async with session.post(
                url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    WildberriesClient._last_request_time[self._throttle_key()] = time.monotonic() + 5.0
                    raise WBAPIError("Лимит запросов WB при отправке ответа (429)", status_code=429)

                if resp.status in (200, 204):
                    return

                err_text = await resp.text()
                raise WBAPIError(
                    f"Ошибка публикации ответа WB ({resp.status}): {err_text[:200]}",
                    status_code=resp.status,
                )

    async def get_unprocessed_questions(self, take: int = 100, skip: int = 0) -> List[Dict[str, Any]]:
        """Получение неотвеченных вопросов покупателей Wildberries."""
        await self._rate_limit_throttle()
        url = f"{self.BASE_URL}/api/v1/questions"
        params = {
            "isAnswered": "false",
            "take": max(1, min(take, 5000)),
            "skip": max(0, skip),
            "order": "dateDesc",
        }
        async with http_session() as session:
            async with session.get(
                url, headers=self.headers, params=params, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    WildberriesClient._last_request_time[self._throttle_key()] = time.monotonic() + 5.0
                    raise WBAPIError("Лимит запросов WB при получении вопросов (429)", status_code=429)
                if resp.status != 200:
                    text = await resp.text()
                    raise WBAPIError(
                        f"Ошибка получения вопросов WB ({resp.status}): {text[:200]}",
                        status_code=resp.status,
                    )
                data = await resp.json()
                data_block = data.get("data", {})
                if isinstance(data_block, dict):
                    return data_block.get("questions", []) or []
                return []

    async def publish_question_answer(self, question_id: str, text: str):
        """Публикация ответа на вопрос покупателя Wildberries."""
        await self._rate_limit_throttle()
        url = f"{self.BASE_URL}/api/v1/questions"
        payload = {
            "id": str(question_id).strip(),
            "answer": {"text": text.strip()},
            "state": "wbRu",
        }
        async with http_session() as session:
            async with session.patch(
                url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    WildberriesClient._last_request_time[self._throttle_key()] = time.monotonic() + 5.0
                    raise WBAPIError("Лимит запросов WB при ответе на вопрос (429)", status_code=429)
                if resp.status in (200, 204):
                    return
                err_text = await resp.text()
                raise WBAPIError(
                    f"Ошибка публикации ответа на вопрос WB ({resp.status}): {err_text[:200]}",
                    status_code=resp.status,
                )

    async def get_product_card_context(self, nm_id: Any) -> Optional[str]:
        """Best-effort получение характеристик и описания карточки WB по nmId или артикулу продавца."""
        query = str(nm_id or "").strip()
        if not query:
            return ""
        await self._rate_limit_throttle()
        url = f"{self.CONTENT_BASE_URL}/content/v2/get/cards/list"
        payload = {"settings": {"cursor": {"limit": 5}, "filter": {"textSearch": query, "withPhoto": -1}}}
        try:
            async with http_session() as session:
                async with session.post(
                    url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status in (401, 403, 404):
                        return ""
                    if resp.status == 429:
                        WildberriesClient._last_request_time[self._throttle_key()] = time.monotonic() + 5.0
                        return None
                    if resp.status != 200:
                        return None
                    data = await resp.json()
        except Exception:
            return None

        cards = data.get("cards") or []
        card = None
        for item in cards:
            if str(item.get("nmID") or item.get("nmId") or "") == query:
                card = item
                break
            if str(item.get("vendorCode") or "").strip().lower() == query.lower():
                card = item
                break
        if not card:
            return ""

        parts = []
        skip_prefixes = ("тн вэд", "сертификат", "декларация", "ставка ндс", "код окпд")
        char_items = []
        for ch in card.get("characteristics") or []:
            if not isinstance(ch, dict):
                continue
            cname = str(ch.get("name") or "").strip()
            if not cname or cname.lower().startswith(skip_prefixes):
                continue
            val = ch.get("value")
            if isinstance(val, list):
                val_str = ", ".join(str(v).strip() for v in val if v is not None and str(v).strip())
            else:
                val_str = str(val).strip() if val is not None else ""
            if val_str:
                char_items.append(f"{cname}: {val_str}")
            if len(char_items) >= 12:
                break
        if char_items:
            parts.append("Характеристики: " + "; ".join(char_items))

        dims = card.get("dimensions") or {}
        if isinstance(dims, dict):
            dim_vals = [dims.get("length"), dims.get("width"), dims.get("height")]
            dim_parts = []
            if all(v for v in dim_vals):
                dim_parts.append(f"{dims['length']}x{dims['width']}x{dims['height']} см")
            if dims.get("weightBrutto"):
                dim_parts.append(f"вес {dims['weightBrutto']} кг")
            if dim_parts:
                parts.append("Габариты: " + ", ".join(dim_parts))

        desc = " ".join(str(card.get("description") or "").split())
        if desc:
            if len(desc) > 300:
                desc = desc[:297].rstrip() + "…"
            parts.append(f"Описание: {desc}")

        result = "\n".join(parts).strip()
        return result[:650] if len(result) > 650 else result
