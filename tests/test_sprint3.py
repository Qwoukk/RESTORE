import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aiogram import Bot
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import GetChat
from telethon.tl.types import Channel, ChatPhotoEmpty
from aiogram.types import CallbackQuery, Chat, Document, Message, Update, User

import bot
import database as db
import listener
import seller_store as store
from extractor import extract_all
from subscriptions import check_subscriptions


class Sprint3Test(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        db_patch = patch.object(db, "DB_PATH", str(Path(directory.name) / "sprint3.db"))
        db_patch.start()
        self.addCleanup(db_patch.stop)

    def application(self, owner=10, username="my_shop"):
        store.choose_role(owner, "seller")
        return store.submit(owner, {
            "shop": "My Shop", "username": username,
            "representative": "Jo", "assortment": "Vintage",
        })

    def payment(self, number, reference, now=None):
        now = now or store.utcnow()
        return store.confirm_payment(number, 99, reference, 150000, now.date(), 1, now)

    def test_old_database_migrates_buyers_and_keeps_legacy_channels(self):
        with closing(sqlite3.connect(db.DB_PATH)) as conn:
            conn.executescript("""
                CREATE TABLE users (id INTEGER PRIMARY KEY, telegram_id INTEGER UNIQUE, brands TEXT);
                INSERT INTO users(telegram_id, brands) VALUES (7, 'nike');
                CREATE TABLE channels (id INTEGER PRIMARY KEY, username TEXT UNIQUE);
                INSERT INTO channels(username) VALUES ('ExistingShop');
            """)
        db.init_db()
        db.init_db()
        self.assertEqual(db.get_user(7)["role"], "buyer")
        self.assertEqual(db.get_user(7)["brands"], "nike")
        self.assertEqual(db.get_channels(), ["ExistingShop"])
        with self.assertRaises(store.SellerError):
            self.application(username="@existingshop")

    def test_validation_revision_multiple_channels_and_isolation(self):
        for raw in ("https://example.org/my_shop", "https://t.me/+invite", "t.me/my_shop/42", "@1shop", "t.me/joinchat"):
            self.assertIsNone(store.channel_name(raw))
        number = self.application(username="https://t.me/My_Shop")
        with self.assertRaises(store.SellerError):
            self.application(11, "@my_shop")
        self.assertFalse(db.add_channel("MY_SHOP"))
        with self.assertRaises(store.SellerError):
            store.application(number, 11)
        with self.assertRaises(store.SellerError):
            store.moderate(number, 99, "needs_revision")
        store.moderate(number, 99, "needs_revision", "Обновите описание")
        self.assertNotEqual(number, self.application())
        self.application(username="another_shop")
        self.assertEqual(len(store.listing("applications", 10)), 3)

    def test_confirm_payment_month_boundary_and_deduplication(self):
        number = self.application()
        now = datetime(2028, 1, 31, 12)
        with self.assertRaises(store.SellerError):
            self.payment(number, "first", now)
        store.moderate(number, 99, "reviewing")
        store.moderate(number, 99, "awaiting_payment")
        self.assertEqual(db.get_channels(), [])
        self.assertEqual(self.payment(number, "first", now)[1], "2028-02-29 12:00:00")
        with self.assertRaises(store.SellerError):
            self.payment(number, "first", now)
        self.assertEqual(self.payment(number, "second", now)[1], "2028-03-29 12:00:00")
        db.init_db()
        self.assertEqual(store.application(number, 10)["status"], "approved")
        self.assertEqual(db.get_channels(), ["my_shop"])
        self.assertEqual(self.payment(number, "late", datetime(2028, 4, 15))[1], "2028-05-15 00:00:00")

    async def test_expiry_hides_catalog_favorites_and_notification_without_worker(self):
        number = self.application()
        store.moderate(number, 99, "awaiting_payment")
        self.payment(number, "old", store.utcnow() - timedelta(days=60))
        self.assertTrue(db.add_channel("legacy_shop"))
        text = "Кроссовки Nike Air Max, 42 размер, 7000р"
        fields = extract_all(text)
        post_id, _ = db.save_post("MY_SHOP", 7, text, None, "https://t.me/my_shop/7", fields)
        db.add_favorite(20, post_id)
        db.upsert_user_field(20, gender="male", brands="nike", foot_size=41)
        db.log_event(20, "card_view", post_id)
        self.assertEqual(db.get_posts(), [])
        self.assertEqual(db.get_channels(), ["legacy_shop"])
        self.assertEqual(db.get_favorites(20), [])
        self.assertEqual(db.count_favorites(20), 0)
        self.assertIsNotNone(db.get_post(post_id))
        self.assertIsNone(db.get_post(post_id, visible_only=True))
        telegram = AsyncMock()
        await listener.notify_matching_users(telegram, post_id, "my_shop", 7, text, fields)
        telegram.send_message.assert_not_awaited()
        store.subscriptions_due()
        self.assertEqual(store.application(number)["subscription_status"], "expired")

        self.payment(number, "renew")
        self.assertEqual(db.get_posts()[0]["id"], post_id)
        self.assertEqual(db.get_favorites(20)[0]["id"], post_id)
        self.assertEqual(store.statistics(number, 10), (1, {"card_view": 1}))
        with self.assertRaises(store.SellerError):
            store.statistics(number, 20)

    async def test_listener_refreshes_reactivated_channel_even_if_already_tracked(self):
        number = self.application()
        store.moderate(number, 99, "awaiting_payment")
        self.payment(number, "old", store.utcnow() - timedelta(days=60))
        self.payment(number, "new")
        self.assertEqual(store.pending_refreshes(), {"my_shop": "new"})
        existing = Channel(id=42, title="Shop", photo=ChatPhotoEmpty(), date=store.utcnow(),
                           username="my_shop", broadcast=True)
        channels = {"my_shop": existing}
        client = AsyncMock()
        client.get_entity.return_value = existing
        with patch("listener.sync_channel", AsyncMock(return_value=(0, 0, 0))) as sync:
            await listener.reload_channels(client, AsyncMock(), channels, {42: "my_shop"}, once=True)
        sync.assert_awaited_once_with(client, "my_shop", existing)
        self.assertEqual(store.pending_refreshes(), {})

    async def test_reminders_retry_failed_delivery_and_send_each_threshold_once(self):
        number = self.application()
        store.moderate(number, 99, "awaiting_payment")
        now = store.utcnow()
        expiry = datetime.fromisoformat(self.payment(number, "first")[1])
        telegram = AsyncMock()
        with patch("subscriptions.store.utcnow", return_value=expiry - timedelta(days=7)):
            with patch("subscriptions.deliver", AsyncMock(side_effect=[False, True])) as deliver:
                for _ in range(3):
                    await check_subscriptions(telegram)
                self.assertEqual(deliver.await_count, 2)
        for days in (3, 1):
            with patch("subscriptions.store.utcnow", return_value=expiry - timedelta(days=days)):
                await check_subscriptions(telegram)
                await check_subscriptions(telegram)
        self.assertEqual(telegram.send_message.await_count, 2)
        with patch("subscriptions.store.utcnow", return_value=expiry):
            await check_subscriptions(telegram)
        self.assertEqual(store.application(number)["subscription_status"], "expired")
        self.assertGreater(expiry, now)

    def test_dialog_persistence_and_close_reopen(self):
        number = self.application()
        store.save_message(number, 10, False, "Чек", "document", "file42", 1)
        store.save_message(number, 99, True, "Получено", "text", None, 1)
        self.assertIsNone(store.save_message(number, 10, False, "Чек", "document", "file42", 1))
        with self.assertRaises(store.SellerError):
            store.history(number, 11)
        store.set_dialog(number, False)
        with self.assertRaises(store.SellerError):
            store.save_message(number, 10, False, "?", "text", None, 2)
        db.init_db()
        store.set_dialog(number, True)
        _, history = store.history(number, 10)
        self.assertEqual([row["body"] for row in history], ["Получено", "Чек"])
        self.assertEqual(history[-1]["file_id"], "file42")

    async def test_dispatcher_role_form_moderation_and_manual_payment(self):
        telegram = Bot("123456:TEST_TOKEN", session=AsyncMock())
        dispatcher = bot.create_dispatcher()
        update_id = 0

        async def feed(user_id, value, callback=False, document=None):
            nonlocal update_id
            update_id += 1
            user = User(id=user_id, first_name="Test", is_bot=False)
            message = Message(message_id=update_id, date=store.utcnow(), from_user=user,
                              chat=Chat(id=user_id, type=ChatType.PRIVATE),
                              text=value if document is None else None, document=document,
                              caption=value if document else None)
            event = (Update(update_id=update_id, callback_query=CallbackQuery(
                id=str(update_id), from_user=user, chat_instance="test", message=message, data=value,
            )) if callback else Update(update_id=update_id, message=message))
            await dispatcher.feed_update(telegram, event)

        with patch("bot.admin_ids", return_value={99}), patch.object(
            Bot, "get_chat", AsyncMock(return_value=Chat(id=-10021, type=ChatType.CHANNEL, username="my_shop")),
        ):
            await feed(10, "/start")
            await feed(10, "s3:role:seller", True)
            await feed(11, "/start")
            await feed(11, "s3:role:buyer", True)
            self.assertEqual(db.get_user(11)["role"], "buyer")
            await feed(10, "s3:new", True)
            for field in ("Shop", "t.me/my_shop", "Jo", "Vintage", "-", "-"):
                await feed(10, field)
            await feed(10, "s3:submit", True)
            number = store.listing("applications", 10)[0]["id"]
            await feed(11, f"s3:decision:awaiting_payment:{number}", True)
            self.assertEqual(store.application(number)["status"], "pending")
            await feed(99, f"s3:decision:awaiting_payment:{number}", True)
            decision = telegram.session.await_args.args[1]
            self.assertIn(f"s3:payment:{number}", [r[0].callback_data for r in decision.reply_markup.inline_keyboard])
            self.assertEqual(db.get_channels(), [])

            await feed(10, f"s3:app:s:{number}", True)
            card = telegram.session.await_args.args[1]
            self.assertIn("s3:new", [r[0].callback_data for r in card.reply_markup.inline_keyboard])
            await feed(10, "s3:new", True)
            for field in ("Shop Two", "t.me/second_shop", "Jo", "Vintage", "-", "-"):
                await feed(10, field)
            await feed(10, "s3:submit", True)
            second = store.listing("applications", 10)[0]["id"]
            self.assertNotEqual(number, second)
            self.assertEqual(store.application(number)["status"], "awaiting_payment")

            await feed(99, f"s3:payment:{number}", True)
            await feed(99, f"payment_001 1500.00 {store.utcnow().date().isoformat()} 1")
            confirmation = next(
                button.callback_data
                for call in reversed(telegram.session.await_args_list)
                if getattr(call.args[1], "reply_markup", None)
                for row in getattr(call.args[1].reply_markup, "inline_keyboard", [])
                for button in row if button.callback_data.startswith("s3:confirm:")
            )
            await feed(99, confirmation, True)
            self.assertEqual(db.get_channels(), ["my_shop"])
            await feed(99, "s3:list:applications", True)
            queue = telegram.session.await_args.args[1].reply_markup.inline_keyboard
            self.assertTrue(any(r[0].callback_data == f"s3:app:a:{second}" for r in queue))
            paid = next(r[0] for r in queue if r[0].callback_data == f"s3:app:a:{number}")
            self.assertTrue(paid.text.endswith("Активна"))
            self.assertEqual(store.application(second)["status"], "pending")
            await feed(99, "/review")
            review = telegram.session.await_args.args[1].reply_markup.inline_keyboard
            self.assertIn(f"s3:app:a:{second}", [r[0].callback_data for r in review])
            self.assertNotIn(f"s3:app:a:{number}", [r[0].callback_data for r in review])

            error = TelegramBadRequest(method=GetChat(chat_id="@second_shop"), message="chat not found")
            with patch.object(Bot, "get_chat", AsyncMock(side_effect=error)):
                await feed(99, f"s3:decision:awaiting_payment:{second}", True)
            self.assertEqual(store.application(second)["status"], "pending")
            manual = telegram.session.await_args.args[1].reply_markup.inline_keyboard[0][0].callback_data
            await feed(11, manual, True)
            self.assertEqual(store.application(second)["status"], "pending")
            await feed(99, manual, True)
            self.assertEqual(store.application(second)["status"], "awaiting_payment")
            self.assertEqual(db.get_channels(), ["my_shop"])
            await feed(10, f"s3:reply:s:{number}", True)
            await feed(10, "Оплату отправил", document=Document(file_id="receipt", file_unique_id="receipt-id"))
            await feed(99, f"s3:reply:a:{number}", True)
            await feed(99, "Спасибо")
            _, history = store.history(number, 10)
            self.assertEqual([row["body"] for row in history], ["Спасибо", "Оплату отправил"])
            self.assertEqual(history[-1]["file_id"], "receipt")


            db.upsert_user_field(11, brands="nike", gender="male", foot_size=41, notify_enabled=0)
            await feed(11, "/profile")
            self.assertTrue(any(
                button.callback_data == "s3:home"
                for row in telegram.session.await_args.args[1].reply_markup.inline_keyboard
                for button in row
            ))
            await feed(11, "s3:home", True)
            await feed(11, "s3:new", True)
            self.assertTrue(store.has_seller_profile(11))
            buyer_state = dispatcher.fsm.get_context(bot=telegram, chat_id=11, user_id=11)
            self.assertEqual(await buyer_state.get_state(), "SellerFlow:form")
            await feed(11, "s3:buyer", True)
            self.assertIsNone(await buyer_state.get_state())
            self.assertEqual(db.get_user(11)["brands"], "nike")
            self.assertEqual(db.get_user(11)["notify_enabled"], 0)

            await feed(10, "s3:buyer", True)
            seller_state = dispatcher.fsm.get_context(bot=telegram, chat_id=10, user_id=10)
            self.assertEqual(await seller_state.get_state(), bot.Registration.gender.state)
            self.assertEqual(store.application(number, 10)["status"], "approved")

    async def test_seller_who_filled_buyer_profile_receives_matching_notifications(self):
        store.choose_role(10, "seller")
        db.upsert_user_field(10, gender="male", chest_cm=96, hips_cm=102, foot_size=41,
                             brands="nike", categories="shoes")
        store.choose_role(11, "seller")
        text = "Кроссовки Nike Air Max, 42 размер, 7000р"
        fields = extract_all(text)
        post_id, _ = db.save_post("legacy_shop", 9, text, None, "https://t.me/legacy_shop/9", fields)
        telegram = AsyncMock()
        await listener.notify_matching_users(telegram, post_id, "legacy_shop", 9, text, fields)
        telegram.send_message.assert_awaited_once()
        self.assertEqual(telegram.send_message.await_args.kwargs["chat_id"], 10)


    def test_deleted_application_id_is_not_reused(self):
        number = self.application()
        with store.transaction() as conn:
            conn.execute("DELETE FROM support_dialogs WHERE application_id = ?", (number,))
            conn.execute("DELETE FROM seller_applications WHERE id = ?", (number,))
        self.assertGreater(self.application(), number)
