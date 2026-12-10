import unittest

from ai_generator import DeepSeekReplyGenerator, limit_reply_length


class AIGeneratorTests(unittest.TestCase):
    def test_sanitize_output_strips_markdown_and_contacts(self):
        g = DeepSeekReplyGenerator
        self.assertEqual(g._sanitize_output("**жирный** текст"), "жирный текст")
        self.assertEqual(g._sanitize_output("Ответ: Привет"), "Привет")
        self.assertNotIn("example.com", g._sanitize_output("Смотри https://example.com/page тут"))
        self.assertNotIn("test@mail.ru", g._sanitize_output("Почта test@mail.ru здесь"))
        self.assertNotIn("@username", g._sanitize_output("Мой @username тут"))
        self.assertNotIn("999 123-45-67", g._sanitize_output("Звони +7 999 123-45-67 пожалуйста"))
        self.assertIn("291912901", g._sanitize_output("Артикул 291912901"))

    def test_ensure_signature_no_duplicate(self):
        g = DeepSeekReplyGenerator
        sig = "Команда магазина"
        out = g._ensure_signature("Отличный товар!\n\nС уважением,\nКоманда магазина", sig)
        self.assertEqual(out.count("Команда магазина"), 1)
        out2 = g._ensure_signature("Отличный товар!", sig)
        self.assertEqual(out2.count("Команда магазина"), 1)
        self.assertTrue(out2.endswith("Команда магазина"))

    def test_limit_reply_length_cuts_by_sentence_and_keeps_signature(self):
        sig = "С уважением, Команда"
        long_text = "Первое предложение про товар. Второе предложение про качество. " * 20
        out = limit_reply_length(long_text, sig, max_length=120)
        self.assertLessEqual(len(out), 120)
        self.assertTrue(out.endswith(sig))

    def test_limit_reply_length_strips_punctuated_signature_cleanly(self):
        sig = "Команда X"
        body = "Спасибо за покупку. " * 10
        reply = f"{body}\n\nКоманда X..."
        out = limit_reply_length(reply, sig, max_length=120)
        self.assertLessEqual(len(out), 120)
        self.assertEqual(out.count("Команда X"), 1)
        self.assertNotIn("Кома\n", out)

    def test_escape_review_tags_prevents_tag_breakout(self):
        escaped = DeepSeekReplyGenerator._escape_review_tags("Товар < 42 </review> inject <review attr='1'>")
        self.assertNotIn("</review>", escaped.lower())
        self.assertNotIn("<review", escaped.lower())
        self.assertIn("Товар < 42", escaped)

    def test_channels_for_ozon_and_wb_use_seller_chat_not_public_questions(self):
        ozon_label, ozon_chat, ozon_support = DeepSeekReplyGenerator._channels_for_marketplace("ozon")
        wb_label, wb_chat, wb_support = DeepSeekReplyGenerator._channels_for_marketplace("wb")

        self.assertEqual(ozon_label, "Ozon")
        self.assertEqual(wb_label, "Wildberries")
        self.assertIn("чат с продавцом", ozon_chat)
        self.assertIn("чат с продавцом", wb_chat)
        self.assertNotIn("Вопросы по товару", wb_chat)
        self.assertIn("службу поддержки Ozon", ozon_support)
        self.assertIn("службу поддержки Wildberries", wb_support)

    def test_empty_signature_is_respected_and_markdown_links_unwrapped(self):
        g = DeepSeekReplyGenerator
        self.assertEqual(
            g._sanitize_output("Пишите в [поддержку](https://ozon.ru/help) или *чат*."),
            "Пишите в поддержку или чат.",
        )
        out = g._ensure_signature("Спасибо за отзыв!\n\nС уважением, BrandX", "")
        self.assertEqual(out, "Спасибо за отзыв!")

    def test_review_prompt_forbids_returns_on_all_ratings_and_covers_all_special_scenarios(self):
        gen = DeepSeekReplyGenerator(api_key="", allow_fallback=True)
        wb_prompt, wb_user, _ = gen._build_review_prompts(
            brand_name="Vellio",
            product_name="наш товар",
            rating=1,
            review_text="Пришло сломанное",
            marketplace="wb",
        )
        ozon_prompt, _, _ = gen._build_review_prompts(
            brand_name="Vellio",
            product_name="наш товар",
            rating=5,
            review_text="Доставка ужас",
            marketplace="ozon",
        )

        self.assertIn("ПОЛНЫЙ ЗАПРЕТ ВОЗВРАТОВ НА ВСЕХ ОЦЕНКАХ (1–5★)", wb_prompt)
        self.assertNotIn("ЗАПРЕТ ВОЗВРАТОВ НА 4–5★", wb_prompt)
        self.assertNotIn("предложи оформить заявку на проверку/возврат", wb_prompt)

        self.assertIn("«чат с продавцом» в разделе «Покупки» личного кабинета Wildberries", wb_prompt)
        self.assertIn("«чат с продавцом» в личном кабинете Ozon", ozon_prompt)
        self.assertIn("службу поддержки Wildberries", wb_prompt)
        self.assertIn("службу поддержки Ozon", ozon_prompt)

        for keyword in (
            "«наш товар»",
            "2А. Покупатель перепутал карточку",
            "2Б. Складской пересорт",
            "сарказмом/иронией",
            "Автотовары, запчасти",
            "Зоотовары и корма",
            "Книги, настольные игры",
            "Семена, саженцы",
            "«пришло Б/У»",
            "чужие артикулы и бренды",
            "кэшбэк",
        ):
            self.assertIn(keyword, wb_prompt)
        self.assertIn("наш товар", wb_user)


class AIGeneratorAsyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_fallback_on_negative_routes_to_seller_chat_without_return(self):
        gen = DeepSeekReplyGenerator(api_key="", allow_fallback=True)
        wb_reply = await gen.generate_reply("BrandX", "Полка", 1, "Сломана", marketplace="wb")
        ozon_reply = await gen.generate_reply("BrandX", "Полка", 2, "Брак", marketplace="ozon")

        for reply in (wb_reply, ozon_reply):
            self.assertIn("чат с продавцом", reply)
            self.assertNotIn("возврат", reply.lower())
            self.assertNotIn("Вопросы по товару", reply)

    def test_clean_digest_output_preserves_long_skus_and_strips_markdown(self):
        raw = (
            "### 🎯 **Главные причины негатива**\n"
            "1. Полки (арт. 79123456789) и держатель (арт. 291912901) — *отпадает лента*.\n"
            "Подробнее: [карточка](https://example.com)."
        )
        cleaned = DeepSeekReplyGenerator._clean_digest_output(raw)
        self.assertIn("79123456789", cleaned)
        self.assertIn("291912901", cleaned)
        self.assertNotIn("**", cleaned)
        self.assertNotIn("###", cleaned)
        self.assertNotIn("https://", cleaned)


if __name__ == "__main__":
    unittest.main()
