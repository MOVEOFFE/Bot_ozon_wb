import unittest
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from sqlalchemy import select

import bot
import database
from tests.common import DatabaseTestCase


class PaymentsTests(DatabaseTestCase):

    async def test_extra_balance_used_after_main_quota(self):
        await self.create_user()
        await database.add_extra_replies(42, 1)

        async with database.async_session() as session:
            user = (
                await session.execute(
                    select(database.User).where(database.User.user_id == 42)
                )
            ).scalar_one()
            user.replies_quota_left = 0
            await session.commit()

        self.assertTrue(await database.reserve_reply_quota(42))
        self.assertFalse(await database.reserve_reply_quota(42))

        async with database.async_session() as session:
            user = (
                await session.execute(
                    select(database.User).where(database.User.user_id == 42)
                )
            ).scalar_one()
            self.assertEqual(user.extra_replies_balance, 0)
            self.assertEqual(user.replies_quota_left, 0)

    async def test_promo_code_single_use(self):
        await self.create_user()
        await database.create_promo_code(
            "WELCOME", promo_type="replies", value=50, max_uses=1
        )

        self.assertIsNotNone(await database.use_promo_code("welcome", 42))
        self.assertIsNone(await database.use_promo_code("WELCOME", 42))

        promo = await database.get_promo_code("WELCOME")
        self.assertEqual(promo.used_count, 1)

    async def test_promo_code_per_user_redemption(self):
        await self.create_user(42)
        await self.create_user(43)
        await database.create_promo_code(
            "SHARED", promo_type="replies", value=10, max_uses=100
        )

        self.assertIsNotNone(await database.use_promo_code("shared", 42))
        self.assertIsNotNone(await database.use_promo_code("shared", 43))
        self.assertIsNone(await database.use_promo_code("shared", 42))

        promo = await database.get_promo_code("SHARED")
        self.assertEqual(promo.used_count, 2)

    async def test_pending_payment_lifecycle(self):
        await self.create_user()
        payment = await database.create_pending_payment(
            "pay-1", 42, "plan", "start", 890
        )

        self.assertEqual(len(await database.get_pending_payments("pending")), 1)

        await database.update_pending_payment(payment.id, status="succeeded")

        self.assertEqual(len(await database.get_pending_payments("pending")), 0)
        self.assertEqual(
            (await database.get_pending_payment_by_payment_id("pay-1")).status,
            "succeeded",
        )

    async def test_grant_subscription_rejects_unknown_plan(self):
        await self.create_user()

        self.assertFalse(await database.grant_subscription(42, "agency", 30))
        self.assertTrue(await database.grant_subscription(42, "start", 30))

        async with database.async_session() as session:
            user = (
                await session.execute(
                    select(database.User).where(database.User.user_id == 42)
                )
            ).scalar_one()
            self.assertEqual(user.plan, "start")
            self.assertEqual(user.replies_quota_left, 200)

    async def test_payment_worker_grants_succeeded_payment_even_after_24h(self):
        await self.create_user(42)
        old_time = database.utcnow_naive() - timedelta(hours=30)
        p_ok = await database.create_pending_payment("pay-ok-old", 42, "plan", "start", 890)
        p_pending = await database.create_pending_payment("pay-pend-old", 42, "plan", "start", 890)
        p_net = await database.create_pending_payment("pay-net-old", 42, "plan", "start", 890)
        async with database.async_session() as session:
            for pid in (p_ok.id, p_pending.id, p_net.id):
                row = await session.get(database.PendingPayment, pid)
                row.created_at = old_time
            await session.commit()

        async def fake_status(payment_id: str):
            if payment_id == "pay-ok-old":
                return {"status": "succeeded"}
            if payment_id == "pay-pend-old":
                return {"status": "pending"}
            return None

        telegram = SimpleNamespace(send_message=AsyncMock())
        with patch.object(bot, "get_payment_status", side_effect=fake_status):
            await bot.process_pending_payments_once(telegram)

        self.assertEqual((await database.get_pending_payment_by_payment_id("pay-ok-old")).status, "succeeded")
        self.assertEqual((await database.get_pending_payment_by_payment_id("pay-pend-old")).status, "canceled")
        self.assertEqual((await database.get_pending_payment_by_payment_id("pay-net-old")).status, "pending")
        user = await database.get_user(42)
        self.assertEqual(user.plan, "start")
        self.assertEqual(user.replies_quota_left, 200)

    async def test_redeem_promo_replies_without_preexisting_user_and_higher_plan_protection(self):
        await database.create_promo_code("BONUS25", promo_type="replies", value=25, max_uses=5)
        ok, err, promo = await database.redeem_promo_code("BONUS25", 777001)
        self.assertTrue(ok)
        self.assertEqual(err, "")
        self.assertEqual(promo.used_count, 1)
        new_user = await database.get_user(777001)
        self.assertIsNotNone(new_user)
        self.assertEqual(new_user.extra_replies_balance, 25)

        await self.create_user(42)
        await database.grant_subscription(42, "pro", 30)
        await database.create_promo_code("START30", promo_type="plan", plan_code="start", value=30, max_uses=5)
        ok2, err2, redeemed2 = await database.redeem_promo_code("START30", 42)
        self.assertFalse(ok2)
        self.assertIn("более высокий тариф", err2)
        self.assertIsNone(redeemed2)
        self.assertEqual((await database.get_promo_code("START30")).used_count, 0)
        user42 = await database.get_user(42)
        self.assertEqual(user42.plan, "pro")
        self.assertEqual(user42.replies_quota_left, 2000)

    async def test_low_quota_warning_fires_once_and_resets_on_topup(self):
        await self.create_user(42)
        async with database.async_session() as session:
            user = (await session.execute(select(database.User).where(database.User.user_id == 42))).scalar_one()
            user.replies_quota_left = 15
            await session.commit()

        self.assertEqual(await database.check_and_mark_low_quota_warning(42), 15)
        self.assertIsNone(await database.check_and_mark_low_quota_warning(42))

        await database.add_extra_replies(42, 10)
        user_after = await database.get_user(42)
        self.assertFalse(user_after.low_quota_notified)

    async def test_manual_check_payment_button_fulfills_immediately(self):
        await self.create_user(42)
        payment = await database.create_pending_payment("pay-instant-1", 42, "plan", "start", 890)
        call = SimpleNamespace(
            data=f"check_pay_{payment.id}",
            from_user=SimpleNamespace(id=42),
            bot=SimpleNamespace(send_message=AsyncMock()),
            message=SimpleNamespace(edit_text=AsyncMock()),
            answer=AsyncMock(),
        )
        with patch.object(bot, "get_payment_status", AsyncMock(return_value={"status": "succeeded"})):
            await bot.cb_check_payment(call)

        self.assertEqual((await database.get_pending_payment_by_id(payment.id)).status, "succeeded")
        self.assertEqual((await database.get_user(42)).plan, "start")
        call.message.edit_text.assert_awaited_once()

    async def test_yookassa_receipt_builder_and_email_checkout_flow(self):
        import config
        import yookassa_service

        receipt = yookassa_service.build_receipt_payload(
            890, "Vellio: Старт", "buyer@test.ru", vat_code=1, tax_system_code=2
        )
        self.assertEqual(receipt["customer"]["email"], "buyer@test.ru")
        self.assertEqual(receipt["items"][0]["amount"]["value"], "890.00")
        self.assertEqual(receipt["tax_system_code"], 2)

        await self.create_user(42)
        orig_send_receipt = config.YOOKASSA_SEND_RECEIPT
        config.YOOKASSA_SEND_RECEIPT = True
        try:
            state_data = {}

            async def fake_update(**kwargs):
                state_data.update(kwargs)

            state = SimpleNamespace(
                update_data=AsyncMock(side_effect=fake_update),
                set_state=AsyncMock(),
                get_data=AsyncMock(return_value=state_data),
                clear=AsyncMock(),
            )
            call = SimpleNamespace(
                data="pay_addon_s",
                from_user=SimpleNamespace(id=42),
                message=SimpleNamespace(answer=AsyncMock()),
                answer=AsyncMock(),
            )
            await bot.cb_pay_addon(call, state)
            state.set_state.assert_awaited_once_with(bot.PaymentStates.waiting_email)

            msg = SimpleNamespace(text="buyer@test.ru", from_user=SimpleNamespace(id=42), answer=AsyncMock())
            with patch.object(
                bot,
                "create_payment",
                AsyncMock(return_value={"payment_id": "p-54fz", "payment_url": "https://pay.test/1", "status": "pending"}),
            ) as create_mock:
                await bot.process_payment_email(msg, state)

            create_mock.assert_awaited_once()
            self.assertEqual(create_mock.await_args.kwargs["customer_email"], "buyer@test.ru")
            self.assertEqual((await database.get_user(42)).email, "buyer@test.ru")
        finally:
            config.YOOKASSA_SEND_RECEIPT = orig_send_receipt


if __name__ == "__main__":
    unittest.main()
