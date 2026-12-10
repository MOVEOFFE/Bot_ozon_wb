import html
import logging
import re
from typing import List, Dict, Any, Tuple, Optional
import aiohttp

from http_client import http_session


class OzonAPIError(Exception):
    def __init__(self, message: str, status_code: int = 0):
        super().__init__(message)
        self.status_code = status_code


class OzonClient:
    BASE_URL = "https://api-seller.ozon.ru"

    def __init__(self, client_id: str, api_key: str):
        self.client_id = client_id.strip()
        self.api_key = api_key.strip()
        self.headers = {
            "Client-Id": self.client_id,
            "Api-Key": self.api_key,
            "Content-Type": "application/json",
        }

    async def verify_credentials(self) -> Tuple[bool, str]:
        url = f"{self.BASE_URL}/v1/review/list"
        payload = {"limit": 20}
        try:
            async with http_session() as session:
                async with session.post(
                    url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=15)
                ) as resp:
                    if resp.status == 200:
                        return True, "Успешное подключение к Ozon"
                    if resp.status == 401:
                        return False, "Неверный Client-Id или Api-Key Ozon."
                    if resp.status == 403:
                        return False, "Нет доступа к отзывам Ozon (403). Проверьте права API-ключа («Отзывы») и наличие подписки Ozon Premium Plus / PRO."
                    if resp.status == 429:
                        return False, "Превышен лимит запросов Ozon (429)."
                    text = await resp.text()
                    if resp.status == 400 and ('"code":7' in text.lower() or "permission" in text.lower()):
                        return False, "Нет доступа к отзывам Ozon. Проверьте права API-ключа («Отзывы») и наличие подписки Ozon Premium Plus / PRO."
                    return False, f"Ошибка Ozon ({resp.status}): {text[:150]}"
        except Exception as e:
            return False, f"Сетевая ошибка Ozon: {e}"

    async def get_unprocessed_reviews(self, limit: int = 100, last_id: str = "") -> Dict[str, Any]:
        """
        Получение списка новых (неотвеченных) отзывов с сортировкой от свежих к старым.

        Пагинация у Ozon /v1/review/list — курсорная: следующая страница запрашивается
        через last_id из предыдущего ответа (параметра offset в этом методе нет).
        """
        url = f"{self.BASE_URL}/v1/review/list"
        payload = {
            "limit": max(20, min(limit, 100)),
            "last_id": last_id or "",
            "sort_dir": "DESC",
            "status": "UNPROCESSED",
        }

        timeout = aiohttp.ClientTimeout(total=30)
        async with http_session() as session:
            async with session.post(url, headers=self.headers, json=payload, timeout=timeout) as resp:
                if resp.status == 429:
                    raise OzonAPIError("Лимит запросов Ozon превышен (429)", status_code=429)

                if resp.status != 200:
                    err_text = await resp.text()
                    # Fallback только для ошибки валидации параметра status.
                    if resp.status != 400 or "status" not in err_text.lower():
                        raise OzonAPIError(
                            f"Ошибка Ozon ({resp.status}): {err_text[:150]}",
                            status_code=resp.status,
                        )
                    payload.pop("status", None)
                    async with session.post(
                        url, headers=self.headers, json=payload, timeout=timeout
                    ) as retry_resp:
                        if retry_resp.status == 429:
                            raise OzonAPIError("Лимит запросов Ozon превышен (429)", status_code=429)
                        if retry_resp.status != 200:
                            err_text = await retry_resp.text()
                            raise OzonAPIError(
                                f"Ошибка Ozon ({retry_resp.status}): {err_text[:150]}",
                                status_code=retry_resp.status,
                            )
                        data = await retry_resp.json()
                else:
                    data = await resp.json()

                result_block = data.get("result") or {}
                reviews = data.get("reviews") if "reviews" in data else result_block.get("reviews", [])
                reviews = reviews or []
                has_next = bool(data.get("has_next"))
                next_last_id = data.get("last_id", "") or ""

                return {
                    "reviews": reviews,
                    "has_next": has_next,
                    "last_id": next_last_id,
                }

    async def get_product_names(self, skus: List[int]) -> Dict[int, str]:
        valid_skus = []
        for s in skus:
            if s is not None:
                try:
                    valid_skus.append(int(s))
                except (TypeError, ValueError):
                    pass
        valid_skus = list(dict.fromkeys(valid_skus))
        if not valid_skus:
            return {}

        payload = {"sku": valid_skus}
        names_map: Dict[int, str] = {}

        try:
            async with http_session() as session:
                for endpoint in ("/v2/product/info/list", "/v3/product/info/list"):
                    url = f"{self.BASE_URL}{endpoint}"
                    async with session.post(
                        url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=20)
                    ) as resp:
                        if resp.status != 200:
                            continue
                        data = await resp.json()
                        items = data.get("items") or (data.get("result") or {}).get("items") or []
                        for item in items:
                            sku = item.get("sku") or item.get("id")
                            name = item.get("name")
                            if sku and name:
                                names_map[int(sku)] = name
                        break
        except Exception as e:
            logging.error(f"Ozon get_product_names error: {e}")

        return names_map

    async def publish_reply(self, review_id: str, text: str):
        url = f"{self.BASE_URL}/v1/review/comment/create"
        payload = {
            "review_id": review_id,
            "text": text,
        }

        async with http_session() as session:
            async with session.post(
                url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    raise OzonAPIError("Лимит запросов Ozon при отправке ответа (429)", status_code=429)

                if resp.status not in (200, 201, 204):
                    err_text = await resp.text()
                    raise OzonAPIError(
                        f"Ошибка публикации ответа Ozon ({resp.status}): {err_text[:200]}",
                        status_code=resp.status,
                    )

    async def has_seller_comment(self, review_id: str) -> bool:
        """Проверяет, оставил ли продавец комментарий под отзывом (is_owner / is_official)."""
        url = f"{self.BASE_URL}/v1/review/comment/list"
        payload = {"review_id": str(review_id), "limit": 100}
        async with http_session() as session:
            async with session.post(
                url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=20)
            ) as resp:
                if resp.status == 429:
                    raise OzonAPIError("Лимит запросов Ozon при проверке комментариев (429)", status_code=429)
                if resp.status != 200:
                    err_text = await resp.text()
                    raise OzonAPIError(
                        f"Ошибка проверки комментариев Ozon ({resp.status}): {err_text[:150]}",
                        status_code=resp.status,
                    )
                data = await resp.json()
                result = data.get("result") or data
                comments = result.get("comments", []) or []
                return any(c.get("is_owner") or c.get("is_official") for c in comments)

    async def get_unprocessed_questions(self, last_id: str = "") -> Dict[str, Any]:
        """Получение новых вопросов покупателей Ozon."""
        url = f"{self.BASE_URL}/v1/question/list"
        payload = {"filter": {"status": "NEW"}, "last_id": last_id or ""}
        async with http_session() as session:
            async with session.post(
                url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    raise OzonAPIError("Лимит запросов Ozon при получении вопросов (429)", status_code=429)
                if resp.status != 200:
                    err_text = await resp.text()
                    raise OzonAPIError(
                        f"Ошибка получения вопросов Ozon ({resp.status}): {err_text[:150]}",
                        status_code=resp.status,
                    )
                data = await resp.json()
                result_block = data.get("result") or {}
                questions = data.get("questions") if "questions" in data else result_block.get("questions", [])
                next_last_id = data.get("last_id") or result_block.get("last_id") or ""
                return {"questions": questions or [], "last_id": next_last_id}

    async def publish_question_answer(self, question_id: str, sku: int, text: str):
        """Публикация ответа на вопрос покупателя Ozon."""
        url = f"{self.BASE_URL}/v1/question/answer/create"
        payload = {"question_id": str(question_id), "sku": int(sku), "text": text}
        async with http_session() as session:
            async with session.post(
                url, headers=self.headers, json=payload, timeout=aiohttp.ClientTimeout(total=30)
            ) as resp:
                if resp.status == 429:
                    raise OzonAPIError("Лимит запросов Ozon при ответе на вопрос (429)", status_code=429)
                if resp.status not in (200, 201, 204):
                    err_text = await resp.text()
                    raise OzonAPIError(
                        f"Ошибка публикации ответа на вопрос Ozon ({resp.status}): {err_text[:200]}",
                        status_code=resp.status,
                    )

    async def get_product_card_context(self, sku: Any) -> Optional[str]:
        """Best-effort получение описания и габаритов карточки Ozon по SKU."""
        try:
            sku_int = int(str(sku or "").strip())
        except (TypeError, ValueError):
            return ""

        product_id = None
        offer_id = None
        try:
            async with http_session() as session:
                for endpoint in ("/v3/product/info/list", "/v2/product/info/list"):
                    async with session.post(
                        f"{self.BASE_URL}{endpoint}",
                        headers=self.headers,
                        json={"sku": [sku_int]},
                        timeout=aiohttp.ClientTimeout(total=15),
                    ) as resp:
                        if resp.status in (401, 403, 404):
                            return ""
                        if resp.status == 429 or resp.status >= 500:
                            return None
                        if resp.status != 200:
                            continue
                        data = await resp.json()
                        items = data.get("items") or (data.get("result") or {}).get("items") or []
                        if items:
                            product_id = items[0].get("id")
                            offer_id = items[0].get("offer_id")
                        break

                if not product_id and not offer_id:
                    return ""

                parts = []
                if offer_id:
                    parts.append(f"Артикул продавца: {offer_id}")

                desc_payload = {"product_id": int(product_id)} if product_id else {"offer_id": str(offer_id)}
                async with session.post(
                    f"{self.BASE_URL}/v1/product/info/description",
                    headers=self.headers,
                    json=desc_payload,
                    timeout=aiohttp.ClientTimeout(total=15),
                ) as desc_resp:
                    if desc_resp.status == 200:
                        d_data = await desc_resp.json()
                        raw_desc = (d_data.get("result") or d_data).get("description") or ""
                        clean_desc = html.unescape(re.sub(r"<[^>]+>", " ", raw_desc))
                        clean_desc = " ".join(clean_desc.split())
                        if clean_desc:
                            if len(clean_desc) > 380:
                                clean_desc = clean_desc[:377].rstrip() + "…"
                            parts.append(f"Описание: {clean_desc}")

                if product_id:
                    for attr_ep in ("/v4/product/info/attributes", "/v3/product/info/attributes"):
                        async with session.post(
                            f"{self.BASE_URL}{attr_ep}",
                            headers=self.headers,
                            json={"filter": {"product_id": [int(product_id)], "visibility": "ALL"}, "limit": 1},
                            timeout=aiohttp.ClientTimeout(total=15),
                        ) as attr_resp:
                            if attr_resp.status != 200:
                                continue
                            a_data = await attr_resp.json()
                            res_list = a_data.get("result") or []
                            if res_list and isinstance(res_list[0], dict):
                                item_a = res_list[0]
                                h, w, d = item_a.get("height"), item_a.get("width"), item_a.get("depth")
                                dim_u = item_a.get("dimension_unit") or "мм"
                                wt = item_a.get("weight")
                                wt_u = item_a.get("weight_unit") or "г"
                                dim_bits = []
                                if h and w and d:
                                    dim_bits.append(f"{h}x{w}x{d} {dim_u}")
                                if wt:
                                    dim_bits.append(f"вес {wt} {wt_u}")
                                if dim_bits:
                                    parts.append("Габариты: " + ", ".join(dim_bits))
                            break
        except Exception:
            return None

        result = "\n".join(parts).strip()
        return result[:650] if len(result) > 650 else result
