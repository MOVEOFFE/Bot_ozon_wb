from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import admin_router
from tests.common import DatabaseTestCase


class AdminRouterTests(DatabaseTestCase):
    async def test_admin_broadcast_escapes_text_and_uses_asyncio(self):
        message = SimpleNamespace(
            text="Важно <b>для всех</b>",
            from_user=SimpleNamespace(id=admin_router.ADMIN_IDS[0]),
            answer=AsyncMock(return_value=SimpleNamespace(edit_text=AsyncMock())),
        )
        state = SimpleNamespace(clear=AsyncMock())
        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(admin_router, "get_all_user_ids", AsyncMock(return_value=[1, 2])), patch.object(
            admin_router.asyncio, "sleep", AsyncMock()
        ):
            await admin_router.process_admin_broadcast(message, state, telegram)
        self.assertEqual(telegram.send_message.await_count, 2)
        for call in telegram.send_message.await_args_list:
            self.assertEqual(call.args[1], "Важно &lt;b&gt;для всех&lt;/b&gt;")
            self.assertEqual(call.kwargs["parse_mode"], "HTML")

    async def test_admin_to_seller_callback_is_handled(self):
        call = SimpleNamespace(
            from_user=SimpleNamespace(id=admin_router.ADMIN_IDS[0]),
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(clear=AsyncMock())
        with patch("bot.get_main_dashboard_view", AsyncMock(return_value=("Dashboard", None))):
            await admin_router.cb_admin_to_seller(call, state)
        call.message.edit_text.assert_awaited_once_with("Dashboard", reply_markup=None, parse_mode="HTML")
        state.clear.assert_awaited_once()

    async def test_users_page_displays_extra_replies_balance(self):
        await self.create_user(42)
        import database

        await database.add_extra_replies(42, 150)
        users, total, counts = await database.get_users_page(0, 10)
        text, _ = admin_router._build_users_page(users, total, 0, counts, set())
        self.assertIn("50+150", text)

    async def test_admin_search_user_card_and_quick_extra_replies(self):
        import database

        await self.create_user(42)
        await database.update_user_profile(42, first_name="Иван", last_name="Тест", username="ivan_wb")
        shop = await database.create_shop(42, "wildberries", "WB Shop", wb_token="secret")
        await database.increment_shop_error_streak(shop.id, "Токен истёк")
        p = await database.create_pending_payment("pay-crm-1", 42, "plan", "start", 890)
        await database.update_pending_payment(p.id, status="succeeded")

        by_uname = await database.search_users("@ivan_wb")
        by_name = await database.search_users("иван")
        self.assertEqual([u.user_id for u in by_uname], [42])
        self.assertEqual([u.user_id for u in by_name], [42])

        details = await database.get_admin_user_details(42)
        self.assertEqual(details["paid_total"], 890)
        self.assertEqual(len(details["shops"]), 1)

        call = SimpleNamespace(
            data="admin_give_replies:42:150",
            from_user=SimpleNamespace(id=admin_router.ADMIN_IDS[0]),
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            answer=AsyncMock(),
        )
        state = SimpleNamespace(clear=AsyncMock())
        telegram = SimpleNamespace(send_message=AsyncMock())
        await admin_router.cb_admin_give_replies(call, state, telegram)
        self.assertEqual((await database.get_user(42)).extra_replies_balance, 150)
        telegram.send_message.assert_awaited_once()

    async def test_admin_finance_and_promo_toggle(self):
        import database

        await self.create_user(42)
        p1 = await database.create_pending_payment("pay-f1", 42, "plan", "start", 890)
        await database.update_pending_payment(p1.id, status="succeeded")
        await database.create_pending_payment("pay-f2", 42, "plan", "basic", 1690)

        fin = await database.get_finance_metrics()
        self.assertEqual(fin["total_rub"], 890)
        self.assertEqual(fin["total_count"], 1)
        self.assertEqual(fin["pending_count"], 1)

        fin_call = SimpleNamespace(
            data="admin_finance",
            from_user=SimpleNamespace(id=admin_router.ADMIN_IDS[0]),
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            answer=AsyncMock(),
        )
        await admin_router.cb_admin_finance(fin_call)
        self.assertIn("890 ₽", fin_call.message.edit_text.await_args.args[0])

        promo = await database.create_promo_code("TOGGLE1", promo_type="replies", value=50, max_uses=10)
        toggle_call = SimpleNamespace(
            data=f"admin_promo_toggle:{promo.id}:0",
            from_user=SimpleNamespace(id=admin_router.ADMIN_IDS[0]),
            message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
            answer=AsyncMock(),
        )
        await admin_router.cb_admin_promo_toggle(toggle_call)
        self.assertFalse((await database.get_promo_code("TOGGLE1")).is_active)
        await admin_router.cb_admin_promo_toggle(toggle_call)
        self.assertTrue((await database.get_promo_code("TOGGLE1")).is_active)

    async def test_non_admin_cannot_access_admin_panel_or_grant_subscription(self):
        import database

        await self.create_user(42)
        state = SimpleNamespace(clear=AsyncMock(), set_state=AsyncMock(), get_data=AsyncMock(return_value={"target_user_id": 42, "selected_plan": "pro"}))
        msg = SimpleNamespace(text="🛡 Супер-Админка", from_user=SimpleNamespace(id=42), answer=AsyncMock())
        await admin_router.btn_admin_panel(msg, state)
        msg.answer.assert_not_awaited()

        call_days = SimpleNamespace(
            data="admin_days_365",
            from_user=SimpleNamespace(id=42),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        telegram = SimpleNamespace(send_message=AsyncMock())
        await admin_router.cb_admin_choose_days(call_days, state, telegram)
        call_days.message.edit_text.assert_not_awaited()
        self.assertEqual((await database.get_user(42)).plan, "trial")

        call_replies = SimpleNamespace(
            data="admin_give_replies:42:500",
            from_user=SimpleNamespace(id=42),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        await admin_router.cb_admin_give_replies(call_replies, state, telegram)
        self.assertEqual((await database.get_user(42)).extra_replies_balance, 0)
