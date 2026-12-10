from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import database
from tests.common import DatabaseTestCase, callback


class BotTests(DatabaseTestCase):
    async def test_shop_view_escapes_external_text(self):
        shop = await database.create_shop(
            42,
            "wildberries",
            "Name <b>& _",
            wb_token="secret",
        )
        shop = await database.update_shop(
            shop.id,
            signature_text="Sig <script>",
            stop_words="брак & <возврат>",
        )
        text, keyboard = await bot.build_shop_view(shop)
        self.assertIn("Name &lt;b&gt;&amp; _", text)
        self.assertIn("Sig &lt;script&gt;", text)
        self.assertIn("брак &amp; &lt;возврат&gt;", text)
        self.assertNotIn("Name <b>", text)
        self.assertTrue(keyboard.inline_keyboard)

    async def test_set_tone_uses_no_callback_mutation(self):
        shop = await database.create_shop(42, "wildberries", "Shop", wb_token="secret")
        call = callback(f"set_tone_{shop.id}_friendly")
        await bot.cb_set_tone(call)
        self.assertEqual(call.data, f"set_tone_{shop.id}_friendly")
        updated = await database.get_shop_by_id(shop.id)
        self.assertEqual(updated.tone_style, "friendly")
        call.message.edit_text.assert_awaited_once()

    async def test_foreign_user_cannot_change_or_delete_shop(self):
        shop = await database.create_shop(42, "wildberries", "Shop", wb_token="secret")
        call = callback(f"set_tone_{shop.id}_expert", user_id=999)
        await bot.cb_set_tone(call)
        updated = await database.get_shop_by_id(shop.id)
        self.assertEqual(updated.tone_style, "standard")
        self.assertTrue(call.answer.await_args.kwargs["show_alert"])

        call = callback(f"do_delete_{shop.id}", user_id=999)
        await bot.cb_do_delete(call)
        self.assertIsNotNone(await database.get_shop_by_id(shop.id))
        self.assertTrue(call.answer.await_args.kwargs["show_alert"])

    async def test_delete_shop_by_owner(self):
        shop = await database.create_shop(42, "wildberries", "Shop", wb_token="secret")
        call = callback(f"do_delete_{shop.id}", user_id=42)
        await bot.cb_do_delete(call)
        self.assertIsNone(await database.get_shop_by_id(shop.id))
        call.message.edit_text.assert_awaited()

    async def test_resume_all_respects_trial_limit(self):
        await self.create_user(42)
        await database.grant_subscription(42, "pro", 30)
        first = await database.create_shop(42, "wildberries", "First", wb_token="one")
        second = await database.create_shop(42, "ozon", "Second", ozon_client_id="id", ozon_api_key="two")
        await database.grant_subscription(42, "trial", 30)
        call = callback("resume_all_shops")
        await bot.cb_resume_all(call)
        shops = await database.get_user_shops(42)
        self.assertEqual(sum(shop.is_running for shop in shops), 1)
        self.assertIn("пропущено из-за лимита", call.answer.await_args.kwargs["text"])
        self.assertEqual((await database.get_shop_by_id(first.id)).is_running, True)
        self.assertEqual((await database.get_shop_by_id(second.id)).is_running, False)

    async def test_wb_token_connection_regression(self):
        call_state = SimpleNamespace(
            get_data=AsyncMock(return_value={"shop_name": "WB Shop", "chosen_marketplace": "wildberries"}),
            clear=AsyncMock(),
        )
        status_message = SimpleNamespace(edit_text=AsyncMock())
        message = SimpleNamespace(
            text="secret-token",
            from_user=SimpleNamespace(id=42),
            bot=SimpleNamespace(send_message=AsyncMock()),
            delete=AsyncMock(),
            answer=AsyncMock(side_effect=[status_message, None]),
        )
        with patch.object(bot.WildberriesClient, "verify_credentials", AsyncMock(return_value=(True, "OK"))):
            await bot.process_wb_token(message, call_state)
        shops = await database.get_user_shops(42)
        self.assertEqual(len(shops), 1)
        self.assertEqual(shops[0].marketplace, "wildberries")
        self.assertEqual(database.get_decrypted_wb_token(shops[0]), "secret-token")
        message.delete.assert_awaited_once()

    async def test_ozon_queue_publishes_logs_and_decrements_quota_once(self):
        shop = await self.create_running_shop(marketplace="ozon")
        user_before = await database.get_or_create_user(42)
        review = {
            "id": "ozon-review-1",
            "sku": 123,
            "rating": 5,
            "text": "",
            "published_at": datetime.now(timezone.utc).isoformat(),
            "photos_amount": 0,
            "videos_amount": 0,
            "comments_amount": 0,
            "status": "UNPROCESSED",
        }
        client = SimpleNamespace(
            get_unprocessed_reviews=AsyncMock(return_value={"reviews": [review], "has_next": False, "last_id": ""}),
            get_product_names=AsyncMock(return_value={123: "Product <One>"}),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Generated reply <safe>"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "OzonClient", return_value=client), patch.object(bot, "interruptible_sleep", AsyncMock(return_value=True)):
            result = await bot.process_ozon_queue(telegram, shop, ai)
            self.assertTrue(result)
            client.publish_reply.assert_awaited_once_with(review_id="ozon-review-1", text="Generated reply <safe>")
            self.assertIn("без текстового отзыва", ai.generate_reply.await_args.kwargs["review_text"])
            self.assertEqual(await database.get_shop_reply_count(shop.id), 1)
            self.assertTrue(await database.is_review_processed(shop.id, "ozon", "ozon-review-1"))
            user_after = await database.get_or_create_user(42)
            self.assertEqual(user_after.replies_quota_left, user_before.replies_quota_left - 1)

            await bot.process_ozon_queue(telegram, shop, ai)
            self.assertEqual(client.publish_reply.await_count, 1)

    async def test_ozon_review_with_foreign_comment_is_processed(self):
        shop = await self.create_running_shop(marketplace="ozon")
        review = {
            "id": "ozon-fc-1",
            "sku": 123,
            "rating": 5,
            "text": "норм",
            "published_at": datetime.now(timezone.utc).isoformat(),
            "photos_amount": 0,
            "videos_amount": 0,
            "comments_amount": 1,
            "status": "UNPROCESSED",
        }
        client = SimpleNamespace(
            get_unprocessed_reviews=AsyncMock(return_value={"reviews": [review], "has_next": False, "last_id": ""}),
            get_product_names=AsyncMock(return_value={123: "Product"}),
            has_seller_comment=AsyncMock(return_value=False),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Reply"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "OzonClient", return_value=client), patch.object(
            bot, "interruptible_sleep", AsyncMock(return_value=True)
        ):
            await bot.process_ozon_queue(telegram, shop, ai)
        client.has_seller_comment.assert_awaited_once_with("ozon-fc-1")
        client.publish_reply.assert_awaited_once()
        self.assertEqual(await database.get_shop_reply_count(shop.id), 1)

    async def test_ozon_review_with_seller_comment_is_skipped(self):
        shop = await self.create_running_shop(marketplace="ozon")
        review = {
            "id": "ozon-sc-1",
            "sku": 123,
            "rating": 5,
            "text": "норм",
            "published_at": datetime.now(timezone.utc).isoformat(),
            "photos_amount": 0,
            "videos_amount": 0,
            "comments_amount": 1,
            "status": "UNPROCESSED",
        }
        client = SimpleNamespace(
            get_unprocessed_reviews=AsyncMock(return_value={"reviews": [review], "has_next": False, "last_id": ""}),
            get_product_names=AsyncMock(return_value={123: "Product"}),
            has_seller_comment=AsyncMock(return_value=True),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Reply"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "OzonClient", return_value=client), patch.object(
            bot, "interruptible_sleep", AsyncMock(return_value=True)
        ):
            await bot.process_ozon_queue(telegram, shop, ai)
        client.publish_reply.assert_not_awaited()
        ai.generate_reply.assert_not_awaited()
        self.assertTrue(await database.is_review_processed(shop.id, "ozon", "ozon-sc-1"))

    async def test_wb_queue_counts_dict_video_and_decrements_quota(self):
        shop = await self.create_running_shop(marketplace="wildberries")
        feedback = {
            "id": "wb-review-1",
            "text": "Хорошо",
            "productValuation": 5,
            "createdDate": datetime.now(timezone.utc).isoformat(),
            "photoLinks": [],
            "video": {"url": "example"},
            "productDetails": {"productName": "WB Product"},
        }
        client = SimpleNamespace(
            get_unprocessed_feedbacks=AsyncMock(return_value=[feedback]),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Reply"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "WildberriesClient", return_value=client), patch.object(bot, "interruptible_sleep", AsyncMock(return_value=True)):
            result = await bot.process_wb_queue(telegram, shop, ai)
            self.assertTrue(result)
            self.assertEqual(ai.generate_reply.await_args.kwargs["videos_count"], 1)
            self.assertEqual(await database.get_shop_reply_count(shop.id), 1)
            self.assertEqual((await database.get_or_create_user(42)).replies_quota_left, 49)

    async def test_media_count_handles_numbers_lists_and_dictionaries(self):
        self.assertEqual(bot.media_count(3), 3)
        self.assertEqual(bot.media_count("2"), 2)
        self.assertEqual(bot.media_count([1, 2]), 2)
        self.assertEqual(bot.media_count({"url": "example"}), 1)
        self.assertEqual(bot.media_count(None), 0)

    async def test_extract_review_photo_urls(self):
        wb = {"photoLinks": [
            {"fullSize": "https://a/f.jpg", "miniSize": "https://a/m.jpg"},
            {"fullSize": "https://b/f.jpg"},
        ]}
        self.assertEqual(bot.extract_review_photo_urls(wb, "wb"), ["https://a/f.jpg", "https://b/f.jpg"])
        ozon = {"photos": [{"url": "https://c/p.jpg"}, {"url": "ftp://bad"}]}
        self.assertEqual(bot.extract_review_photo_urls(ozon, "ozon"), ["https://c/p.jpg"])
        self.assertEqual(bot.extract_review_photo_urls({}, "wb"), [])

    async def test_format_wb_review_text_labels(self):
        fb = {"text": "Норм", "pros": "Качество", "cons": "Запах"}
        out = bot.format_wb_review_text(fb)
        self.assertIn("Комментарий: Норм", out)
        self.assertIn("Достоинства: Качество", out)
        self.assertIn("Недостатки: Запах", out)
        self.assertEqual(bot.format_wb_review_text({"text": "Отлично"}), "Отлично")
        self.assertEqual(bot.format_wb_review_text({"pros": "Плюс"}), "Достоинства: Плюс")

    async def test_date_filter_supports_naive_datetime(self):
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
        old = (datetime.now(timezone.utc) - timedelta(days=10)).replace(tzinfo=None).isoformat()
        self.assertTrue(bot.is_date_fresh(now, 3))
        self.assertFalse(bot.is_date_fresh(old, 3))

    async def test_signature_input_sends_new_view_instead_of_fake_callback(self):
        shop = await database.create_shop(42, "wildberries", "Shop", wb_token="secret")
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"target_shop_id": shop.id}),
            clear=AsyncMock(),
        )
        message = SimpleNamespace(
            text="С уважением, <Команда>",
            from_user=SimpleNamespace(id=42),
            answer=AsyncMock(),
        )
        with patch.object(bot, "send_shop_view", AsyncMock()) as send_view:
            await bot.process_new_signature(message, state)
        self.assertEqual((await database.get_shop_by_id(shop.id)).signature_text, "С уважением, <Команда>")
        send_view.assert_awaited_once_with(message, shop.id, 42)

    async def test_update_ozon_and_wb_keys_persists_new_encrypted_secrets(self):
        await self.create_user(42)
        await database.grant_subscription(42, "pro", 30)
        ozon_shop = await database.create_shop(
            42, "ozon", "Ozon Shop", ozon_client_id="old-cid", ozon_api_key="old-ozon-key"
        )
        wb_shop = await database.create_shop(
            42, "wildberries", "WB Shop", wb_token="old-wb-token"
        )

        with self.assertRaises(ValueError):
            await database.update_shop(ozon_shop.id, user_id=42, nonexistent_field="x")

        ozon_state = SimpleNamespace(
            get_data=AsyncMock(return_value={"target_shop_id": ozon_shop.id, "ozon_client_id": "new-cid"}),
            clear=AsyncMock(),
        )
        ozon_status = SimpleNamespace(edit_text=AsyncMock())
        ozon_msg = SimpleNamespace(
            text="new-ozon-key",
            from_user=SimpleNamespace(id=42),
            delete=AsyncMock(),
            answer=AsyncMock(return_value=ozon_status),
        )
        with patch.object(bot.OzonClient, "verify_credentials", AsyncMock(return_value=(True, "OK"))), patch.object(
            bot, "send_shop_view", AsyncMock()
        ):
            await bot.process_update_ozon_api_key(ozon_msg, ozon_state)

        updated_ozon = await database.get_shop_by_id(ozon_shop.id)
        self.assertEqual(updated_ozon.ozon_client_id, "new-cid")
        self.assertEqual(database.get_decrypted_ozon_key(updated_ozon), "new-ozon-key")

        wb_state = SimpleNamespace(
            get_data=AsyncMock(return_value={"target_shop_id": wb_shop.id}),
            clear=AsyncMock(),
        )
        wb_status = SimpleNamespace(edit_text=AsyncMock())
        wb_msg = SimpleNamespace(
            text="new-wb-token",
            from_user=SimpleNamespace(id=42),
            delete=AsyncMock(),
            answer=AsyncMock(return_value=wb_status),
        )
        with patch.object(bot.WildberriesClient, "verify_credentials", AsyncMock(return_value=(True, "OK"))), patch.object(
            bot, "send_shop_view", AsyncMock()
        ):
            await bot.process_update_wb_token(wb_msg, wb_state)

        updated_wb = await database.get_shop_by_id(wb_shop.id)
        self.assertEqual(database.get_decrypted_wb_token(updated_wb), "new-wb-token")

    async def test_wb_pagination_scans_beyond_300_reviews(self):
        shop = await self.create_running_shop(marketplace="wildberries")
        now_iso = datetime.now(timezone.utc).isoformat()
        non_matching_page = [
            {
                "id": f"skip-{i}",
                "text": "ок",
                "productValuation": 3,
                "createdDate": now_iso,
                "photoLinks": [],
                "productDetails": {"productName": "P"},
            }
            for i in range(100)
        ]
        target_page = [
            {
                "id": "wb-301",
                "text": "Супер!",
                "productValuation": 5,
                "createdDate": now_iso,
                "photoLinks": [],
                "productDetails": {"productName": "WB Product"},
            }
        ]
        client = SimpleNamespace(
            get_unprocessed_feedbacks=AsyncMock(
                side_effect=[non_matching_page, non_matching_page, non_matching_page, target_page]
            ),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Reply"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "WildberriesClient", return_value=client), patch.object(
            bot, "interruptible_sleep", AsyncMock(return_value=True)
        ):
            result = await bot.process_wb_queue(telegram, shop, ai)
        self.assertTrue(result)
        self.assertEqual(client.get_unprocessed_feedbacks.await_count, 4)
        client.publish_reply.assert_awaited_once_with(feedback_id="wb-301", text="Reply")

    async def test_lower_callbacks_handle_invalid_ids_and_deleted_shop_gracefully(self):
        bad_toggle = callback("toggle_cycle_notify_bad")
        await bot.cb_toggle_cycle_notify(bad_toggle)
        self.assertTrue(bad_toggle.answer.await_args.kwargs["show_alert"])

        missing_toggle = callback("toggle_cycle_notify_99999")
        await bot.cb_toggle_cycle_notify(missing_toggle)
        self.assertTrue(missing_toggle.answer.await_args.kwargs["show_alert"])

        bad_unarch = callback("unarchive_abc")
        await bot.cb_unarchive(bad_unarch)
        self.assertTrue(bad_unarch.answer.await_args.kwargs["show_alert"])

        bad_delarch = callback("delarch_abc")
        await bot.cb_del_archived(bad_delarch)
        self.assertTrue(bad_delarch.answer.await_args.kwargs["show_alert"])

        missing_delarch = callback("delarch_99999")
        await bot.cb_del_archived(missing_delarch)
        self.assertTrue(missing_delarch.answer.await_args.kwargs["show_alert"])

        state = SimpleNamespace(update_data=AsyncMock(), set_state=AsyncMock())
        bad_key = callback("update_key_xyz")
        await bot.cb_update_key(bad_key, state)
        self.assertTrue(bad_key.answer.await_args.kwargs["show_alert"])

    async def test_ignored_skus_skips_matching_ozon_and_wb_items(self):
        now_iso = datetime.now(timezone.utc).isoformat()
        ozon_shop = await self.create_running_shop(marketplace="ozon")
        ozon_shop = await database.update_shop(ozon_shop.id, ignored_skus="123, 999888")
        ozon_reviews = [
            {"id": "oz-ign", "sku": 123, "rating": 5, "text": "норм", "published_at": now_iso, "status": "UNPROCESSED"},
            {"id": "oz-ok", "sku": 456, "rating": 5, "text": "супер", "published_at": now_iso, "status": "UNPROCESSED"},
        ]
        ozon_client = SimpleNamespace(
            get_unprocessed_reviews=AsyncMock(return_value={"reviews": ozon_reviews, "has_next": False, "last_id": ""}),
            get_product_names=AsyncMock(return_value={456: "Товар 456"}),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Reply"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "OzonClient", return_value=ozon_client), patch.object(
            bot, "interruptible_sleep", AsyncMock(return_value=True)
        ):
            await bot.process_ozon_queue(telegram, ozon_shop, ai)
        ozon_client.publish_reply.assert_awaited_once_with(review_id="oz-ok", text="Reply")

        await database.grant_subscription(42, "pro", 30)
        wb_shop = await self.create_running_shop(marketplace="wildberries")
        wb_shop = await database.update_shop(wb_shop.id, ignored_skus="999888")
        wb_feedbacks = [
            {"id": "wb-ign", "text": "ок", "productValuation": 5, "createdDate": now_iso, "productDetails": {"nmId": 999888, "productName": "X"}},
            {"id": "wb-ok", "text": "топ", "productValuation": 5, "createdDate": now_iso, "productDetails": {"nmId": 777111, "productName": "Y"}},
        ]
        wb_client = SimpleNamespace(
            get_unprocessed_feedbacks=AsyncMock(return_value=wb_feedbacks),
            publish_reply=AsyncMock(),
        )
        with patch.object(bot, "WildberriesClient", return_value=wb_client), patch.object(
            bot, "interruptible_sleep", AsyncMock(return_value=True)
        ):
            await bot.process_wb_queue(telegram, wb_shop, ai)
        wb_client.publish_reply.assert_awaited_once_with(feedback_id="wb-ok", text="Reply")

    async def test_testai_live_and_custom_do_not_consume_quota(self):
        shop = await self.create_running_shop(marketplace="wildberries")
        quota_before = (await database.get_user(42)).replies_quota_left
        call = callback(f"testai_live_{shop.id}", user_id=42)
        wb_client = SimpleNamespace(
            get_unprocessed_feedbacks=AsyncMock(
                return_value=[{"id": "fb-1", "text": "Класс", "productValuation": 5, "productDetails": {"productName": "Товар"}}]
            )
        )
        with patch.object(bot, "WildberriesClient", return_value=wb_client), patch.object(
            bot.DeepSeekReplyGenerator, "generate_reply", AsyncMock(return_value="Тестовый ответ")
        ):
            await bot.cb_test_ai_live(call)
        call.message.answer.assert_awaited_once()
        self.assertIn("Тестовый ответ", call.message.answer.await_args.args[0])

        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"test_ai_shop_id": shop.id, "test_ai_rating": 4}),
            clear=AsyncMock(),
        )
        msg = SimpleNamespace(text="Хорошо, но долго шло", from_user=SimpleNamespace(id=42), answer=AsyncMock())
        with patch.object(bot.DeepSeekReplyGenerator, "generate_reply", AsyncMock(return_value="Ответ на тест")):
            await bot.process_test_ai_text(msg, state)
        self.assertEqual((await database.get_user(42)).replies_quota_left, quota_before)
        self.assertEqual(await database.get_shop_reply_count(shop.id), 0)

    async def test_api_error_does_not_trigger_false_all_caught_up_notification(self):
        shop = await self.create_running_shop(marketplace="wildberries")
        shop = await database.update_shop(shop.id, notify_cycle_summary=True, max_age_days=0)
        wb_err = SimpleNamespace(get_unprocessed_feedbacks=AsyncMock(side_effect=RuntimeError("502 Bad Gateway")))
        ai = SimpleNamespace(generate_reply=AsyncMock())
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "WildberriesClient", return_value=wb_err):
            await bot.process_wb_queue(telegram, shop, ai)
        telegram.send_message.assert_not_awaited()
        self.assertFalse((await database.get_shop_by_id(shop.id)).all_caught_up_notified)

        wb_empty = SimpleNamespace(get_unprocessed_feedbacks=AsyncMock(return_value=[]))
        with patch.object(bot, "WildberriesClient", return_value=wb_empty):
            await bot.process_wb_queue(telegram, shop, ai)
        telegram.send_message.assert_awaited_once()
        sent_text = telegram.send_message.await_args.args[1]
        self.assertIn("За все время", sent_text)
        self.assertNotIn("0 дн.", sent_text)

    async def test_invalid_non_ascii_or_multiline_keys_rejected_before_http(self):
        self.assertFalse(bot.is_valid_header_secret("токен-кириллица"))
        self.assertFalse(bot.is_valid_header_secret("abc\ndef"))
        self.assertTrue(bot.is_valid_header_secret("eyJhbGciOiJIUzI1NiJ9.test-token"))

        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"shop_name": "WB", "chosen_marketplace": "wildberries"}),
            clear=AsyncMock(),
        )
        msg = SimpleNamespace(
            text="плохой токен\nстрока2",
            from_user=SimpleNamespace(id=42),
            delete=AsyncMock(),
            answer=AsyncMock(),
        )
        with patch.object(bot.WildberriesClient, "verify_credentials", AsyncMock()) as verify_mock:
            await bot.process_wb_token(msg, state)
        verify_mock.assert_not_awaited()
        self.assertIn("недопустимые символы", msg.answer.await_args.args[0])

    async def test_two_shops_ozon_and_wb_process_concurrently_without_blocking(self):
        import asyncio

        await self.create_user(42)
        await database.grant_subscription(42, "pro", 30)
        ozon_shop = await self.create_running_shop(marketplace="ozon")
        wb_shop = await self.create_running_shop(marketplace="wildberries")
        now_iso = datetime.now(timezone.utc).isoformat()

        async def slow_ozon_reviews(**_kwargs):
            await asyncio.sleep(0.05)
            return {
                "reviews": [{"id": "oz-conc-1", "sku": 1, "rating": 5, "text": "Ок", "published_at": now_iso, "status": "UNPROCESSED"}],
                "has_next": False,
                "last_id": "",
            }

        ozon_client = SimpleNamespace(
            get_unprocessed_reviews=AsyncMock(side_effect=slow_ozon_reviews),
            get_product_names=AsyncMock(return_value={1: "Товар Ozon"}),
            publish_reply=AsyncMock(),
        )
        wb_client = SimpleNamespace(
            get_unprocessed_feedbacks=AsyncMock(
                return_value=[{"id": "wb-conc-1", "text": "Ок", "productValuation": 5, "createdDate": now_iso, "productDetails": {"productName": "Товар WB"}}]
            ),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Спасибо!"))
        telegram = SimpleNamespace(send_message=AsyncMock())

        with patch.object(bot, "OzonClient", return_value=ozon_client), patch.object(
            bot, "WildberriesClient", return_value=wb_client
        ), patch.object(bot, "interruptible_sleep", AsyncMock(return_value=True)):
            await asyncio.gather(
                bot.process_single_shop(telegram, ozon_shop, ai),
                bot.process_single_shop(telegram, wb_shop, ai),
            )

        ozon_client.publish_reply.assert_awaited_once()
        wb_client.publish_reply.assert_awaited_once()
        self.assertTrue(await database.is_review_processed(ozon_shop.id, "ozon", "oz-conc-1"))
        self.assertTrue(await database.is_review_processed(wb_shop.id, "wb", "wb-conc-1"))

    async def test_compact_main_menu_and_legacy_menu_compatibility(self):
        import admin_router

        kb_user = bot.get_main_menu_keyboard(is_admin=False)
        self.assertEqual(len(kb_user.keyboard), 2)
        self.assertEqual(sum(len(row) for row in kb_user.keyboard), 4)

        kb_admin = bot.get_main_menu_keyboard(is_admin=True)
        self.assertEqual(len(kb_admin.keyboard), 3)

        for btn_text in ("🏪 Магазины", "📥 Модерация и ответы", "👤 Профиль и тарифы", "❓ Помощь", "🎛 Главная панель", "💳 Тарифы"):
            self.assertIn(btn_text, admin_router.MENU_TEXTS)

    async def test_shop_card_is_compact_and_subtabs_work(self):
        shop = await database.create_shop(42, "wildberries", "Compact Shop", wb_token="secret")
        text, kb = await bot.build_shop_view(shop)
        self.assertLessEqual(len(kb.inline_keyboard), 6)
        self.assertNotIn("Не заданы", text)
        self.assertNotIn("Стоп-слова", text)

        state = SimpleNamespace(clear=AsyncMock())
        for handler, prefix in (
            (bot.cb_shop_filters, "shop_filters_"),
            (bot.cb_shop_ai, "shop_ai_"),
            (bot.cb_shop_manage, "shop_manage_"),
        ):
            foreign = callback(f"{prefix}{shop.id}", user_id=999)
            await handler(foreign, state)
            self.assertTrue(foreign.answer.await_args.kwargs["show_alert"])

            owner = callback(f"{prefix}{shop.id}", user_id=42)
            await handler(owner, state)
            owner.message.edit_text.assert_awaited_once()

    async def test_unified_shops_catalog_and_moderation_hub(self):
        await self.create_user(42)
        await database.grant_subscription(42, "pro", 30)
        shop1 = await database.create_shop(42, "wildberries", "WB One", wb_token="t1")
        await database.create_pending_approval(
            shop_id=shop1.id,
            user_id=42,
            marketplace="wb",
            review_id="r-mod-1",
            product_name="Товар",
            rating=2,
            review_text="плохо",
            proposed_reply="черновик",
        )

        cat_text, cat_kb = await bot.build_shops_catalog(42)
        dash_text, _ = await bot.get_main_dashboard_view(42)
        self.assertEqual(cat_text, dash_text)
        self.assertIn("📥 Ждут модерации: <b>1</b>", cat_text)
        flat_texts = [btn.text for row in cat_kb.inline_keyboard for btn in row]
        self.assertTrue(any("📥 1" in t for t in flat_texts))

        hub_text_1, _ = await bot.build_moderation_hub_view(42)
        self.assertIn("Ожидают проверки: <b>1 шт.</b>", hub_text_1)

        await database.create_shop(42, "ozon", "Ozon Two", ozon_client_id="cid", ozon_api_key="k2")
        hub_text_2, hub_kb_2 = await bot.build_moderation_hub_view(42)
        self.assertIn("Ожидают проверки: <b>1</b>", hub_text_2)
        self.assertTrue(any("📥 Проверить" in btn.text for row in hub_kb_2.inline_keyboard for btn in row))

    async def test_profile_view_callback_and_compact_tariffs_keyboard(self):
        import billing_router

        await self.create_user(42)
        kb = billing_router.build_tariffs_keyboard()
        self.assertLessEqual(len(kb.inline_keyboard), 5)
        self.assertTrue(any(btn.callback_data == "profile_view" for row in kb.inline_keyboard for btn in row))

        call = callback("profile_view", user_id=42)
        state = SimpleNamespace(clear=AsyncMock())
        await bot.cb_profile_view(call, state)
        state.clear.assert_awaited_once()
        call.message.edit_text.assert_awaited_once()
        self.assertIn("Личный кабинет селлера", call.message.edit_text.await_args.args[0])

    async def test_weekly_digest_collects_skus_formats_report_and_runs_once_per_monday(self):
        shop = await self.create_running_shop(marketplace="wildberries")
        await database.record_published_reply(
            shop.id, "wb", "rev-5", "Полки <ванная>", 5, "Отлично!", "Спасибо!", sku="19482710"
        )
        await database.record_published_reply(
            shop.id, "wb", "rev-1", "Полки <ванная>", 1, "Отпадает лента", "Напишите в чат", sku="19482710"
        )
        await database.create_pending_approval(
            shop_id=shop.id,
            user_id=42,
            marketplace="wb",
            review_id="rev-2",
            product_name="Держатель",
            rating=2,
            review_text="Не держит вес",
            proposed_reply="Черновик",
            sku="20491823",
        )

        data = await database.get_weekly_digest_data(shop.id, days=7)
        self.assertEqual(data["replied_count"], 2)
        self.assertEqual(data["by_star"][5], 1)
        self.assertEqual(data["by_star"][1], 1)
        self.assertEqual(data["negative_total_count"], 2)
        skus = {item["sku"] for item in data["problem_products"]}
        self.assertEqual(skus, {"19482710", "20491823"})

        ai_text = (
            "🎯 Главные причины негатива\nКрепление не держит.\n\n"
            "📦 Проблемные товары\n1. Полки <ванная> (арт. 19482710) — отпадает.\n\n"
            "💡 Рекомендация селлеру\nУсилить ленту."
        )
        msg = bot.format_weekly_digest_message(shop, data, ai_text)
        self.assertIn("Еженедельный ИИ-дайджест:", msg)
        self.assertIn("Полки &lt;ванная&gt;", msg)
        self.assertIn("<b>🎯 Главные причины негатива</b>", msg)
        self.assertIn("<b>📦 Проблемные товары</b>", msg)
        self.assertIn("<b>💡 Рекомендация селлеру</b>", msg)

        ai = SimpleNamespace(generate_weekly_digest=AsyncMock(return_value=ai_text))
        telegram = SimpleNamespace(send_message=AsyncMock())

        sunday_utc = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(await bot.process_weekly_digests_once(telegram, ai, now_utc=sunday_utc), 0)
        telegram.send_message.assert_not_awaited()

        monday_utc = datetime(2026, 12, 14, 7, 5, tzinfo=timezone.utc)  # 10:05 МСК
        self.assertEqual(await bot.process_weekly_digests_once(telegram, ai, now_utc=monday_utc), 1)
        telegram.send_message.assert_awaited_once()
        updated_shop = await database.get_shop_by_id(shop.id)
        self.assertEqual(updated_shop.last_weekly_report_week, "2026-W51")

        monday_later_utc = datetime(2026, 12, 14, 8, 0, tzinfo=timezone.utc)
        self.assertEqual(await bot.process_weekly_digests_once(telegram, ai, now_utc=monday_later_utc), 0)
        self.assertEqual(telegram.send_message.await_count, 1)

    async def test_toggle_weekly_report_and_manual_digest_button(self):
        shop = await self.create_running_shop(marketplace="ozon")
        quota_before = (await database.get_user(42)).replies_quota_left

        toggle_call = callback(f"toggle_weekly_report_{shop.id}", user_id=42)
        await bot.cb_toggle_weekly_report(toggle_call)
        self.assertFalse((await database.get_shop_by_id(shop.id)).weekly_report_enabled)

        await database.record_published_reply(
            shop.id, "ozon", "oz-d-1", "Товар", 2, "Брак", "Напишите в чат", sku="555111"
        )
        bot._DIGEST_COOLDOWN.pop(shop.id, None)
        now_call = callback(f"weekly_digest_now_{shop.id}", user_id=42)
        with patch.object(
            bot.DeepSeekReplyGenerator,
            "generate_weekly_digest",
            AsyncMock(return_value="🎯 Главные причины негатива\nБрак."),
        ):
            await bot.cb_weekly_digest_now(now_call)
        now_call.message.answer.assert_awaited_once()
        self.assertIn("Еженедельный ИИ-дайджест", now_call.message.answer.await_args.args[0])
        self.assertEqual((await database.get_user(42)).replies_quota_left, quota_before)

    async def test_product_card_context_cached_and_passed_to_ai(self):
        shop = await self.create_running_shop(marketplace="wildberries")
        now_iso = datetime.now(timezone.utc).isoformat()
        feedbacks = [
            {
                "id": "wb-ctx-1",
                "text": "Какая длина?",
                "productValuation": 5,
                "createdDate": now_iso,
                "productDetails": {"nmId": 123456, "productName": "Штора"},
            },
            {
                "id": "wb-ctx-2",
                "text": "Подойдёт ли на окно?",
                "productValuation": 5,
                "createdDate": now_iso,
                "productDetails": {"nmId": 123456, "productName": "Штора"},
            },
        ]
        wb_client = SimpleNamespace(
            get_unprocessed_feedbacks=AsyncMock(return_value=feedbacks),
            get_product_card_context=AsyncMock(return_value="Характеристики: Длина: 210 см"),
            publish_reply=AsyncMock(),
        )
        ai = SimpleNamespace(generate_reply=AsyncMock(return_value="Длина 210 см"))
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "WildberriesClient", return_value=wb_client), patch.object(
            bot, "interruptible_sleep", AsyncMock(return_value=True)
        ):
            await bot.process_wb_queue(telegram, shop, ai)

        wb_client.get_product_card_context.assert_awaited_once_with("123456")
        self.assertEqual(ai.generate_reply.await_count, 2)
        for call_item in ai.generate_reply.await_args_list:
            self.assertIn("Длина: 210 см", call_item.kwargs["product_context"])

    async def test_onboarding_24h_nudge_fires_once_only_for_recent_shopless_users(self):
        from sqlalchemy import update as sa_update

        u_due = await self.create_user(1001)
        u_with_shop = await self.create_user(1002)
        u_old = await self.create_user(1003)
        await database.create_shop(1002, "wildberries", "Has Shop", wb_token="t")

        now = database.utcnow_naive()
        async with database.async_session() as session:
            await session.execute(
                sa_update(database.User)
                .where(database.User.user_id.in_([u_due.user_id, u_with_shop.user_id]))
                .values(created_at=now - timedelta(hours=25))
            )
            await session.execute(
                sa_update(database.User)
                .where(database.User.user_id == u_old.user_id)
                .values(created_at=now - timedelta(hours=80))
            )
            await session.commit()

        telegram = SimpleNamespace(send_message=AsyncMock())
        sent_first = await bot.process_onboarding_nudges_once(telegram, now=now)
        self.assertEqual(sent_first, 1)
        telegram.send_message.assert_awaited_once()
        self.assertEqual(telegram.send_message.await_args.args[0], 1001)

        sent_second = await bot.process_onboarding_nudges_once(telegram, now=now)
        self.assertEqual(sent_second, 0)

    async def test_referral_program_50_50_and_anti_abuse(self):
        await self.create_user(5001)
        state = SimpleNamespace(clear=AsyncMock())
        msg = SimpleNamespace(
            text="/start ref_5001",
            from_user=SimpleNamespace(id=5002, first_name="New", last_name=None, username="new_user"),
            bot=SimpleNamespace(send_message=AsyncMock()),
            answer=AsyncMock(),
        )
        await bot.cmd_start(msg, state)

        invitee = await database.get_user(5002)
        self.assertEqual(invitee.referred_by, 5001)
        self.assertEqual(invitee.extra_replies_balance, 50)
        self.assertFalse(await database.apply_referral_for_new_user(5002, 5001))
        self.assertFalse(await database.apply_referral_for_new_user(5001, 5001))

        payment = await database.create_pending_payment("pay-ref-1", 5002, "plan", "start", 890)
        telegram = SimpleNamespace(send_message=AsyncMock())
        await bot._fulfill_or_cancel_payment(telegram, payment, {"status": "succeeded"})
        self.assertEqual((await database.get_user(5001)).extra_replies_balance, 50)
        self.assertIsNone(await database.reward_referrer_on_first_payment(5002))

        ref_call = callback("referral_menu", user_id=5001)
        ref_call.bot = SimpleNamespace(get_me=AsyncMock(return_value=SimpleNamespace(username="vellio_test_bot")))
        await bot.cb_referral_menu(ref_call, state)
        ref_text = ref_call.message.edit_text.await_args.args[0]
        self.assertIn("https://t.me/vellio_test_bot?start=ref_5001", ref_text)
        self.assertIn("Заработано ответов: <b>50</b>", ref_text)

    async def test_db_cleanup_trims_old_logs_preserving_reply_counts_and_revenue(self):
        from sqlalchemy import update as sa_update

        shop = await self.create_running_shop(marketplace="ozon")
        await database.record_published_reply(shop.id, "ozon", "old-r", "Товар", 5, "Старый отзыв", "Старый ответ")
        await database.record_published_reply(shop.id, "ozon", "new-r", "Товар", 4, "Свежий отзыв", "Свежий ответ")
        old_app = await database.create_pending_approval(shop.id, 42, "ozon", "app-old", "Т", 2, "Плохо", "Черновик")
        await database.update_pending_approval(old_app.id, status="approved")
        pend_app = await database.create_pending_approval(shop.id, 42, "ozon", "app-pend", "Т", 1, "Ужас", "Черновик")
        canc_pay = await database.create_pending_payment("pay-canc", 42, "plan", "start", 890)
        await database.update_pending_payment(canc_pay.id, status="canceled")
        ok_pay = await database.create_pending_payment("pay-ok", 42, "plan", "start", 890)
        await database.update_pending_payment(ok_pay.id, status="succeeded")

        old_dt = database.utcnow_naive() - timedelta(days=200)
        async with database.async_session() as session:
            await session.execute(
                sa_update(database.ReplyLog)
                .where(database.ReplyLog.review_text == "Старый отзыв")
                .values(created_at=old_dt)
            )
            await session.execute(
                sa_update(database.PendingApproval)
                .where(database.PendingApproval.id.in_([old_app.id, pend_app.id]))
                .values(created_at=old_dt)
            )
            await session.execute(
                sa_update(database.PendingPayment)
                .where(database.PendingPayment.id.in_([canc_pay.id, ok_pay.id]))
                .values(created_at=old_dt)
            )
            await session.commit()

        stats = await database.cleanup_old_db_records()
        self.assertEqual(stats["trimmed_logs"], 1)
        self.assertEqual(stats["deleted_approvals"], 1)
        self.assertEqual(stats["deleted_payments"], 1)
        self.assertEqual(await database.get_shop_reply_count(shop.id), 2)
        self.assertIsNotNone(await database.get_pending_approval(pend_app.id))
        self.assertIsNotNone(await database.get_pending_payment_by_id(ok_pay.id))
