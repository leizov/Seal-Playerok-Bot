from __future__ import annotations

from datetime import date, datetime, timedelta
import logging
import os
import sys
import tempfile
import types as pytypes
import unittest
from unittest.mock import MagicMock, patch


REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

# Повторно используем минимальные заглушки сторонних пакетов (aiogram, curl_cffi, colorama и т.д.)
from tests.test_universal_upgrades import _install_missing_third_party_stubs

_install_missing_third_party_stubs()


class TestSealApiKeyMigration(unittest.TestCase):
    def test_weekly_to_daily_cadence_no_quiet_hours_and_force_on_restart(self):
        from core import api_key_migration as mig

        # Интервалы: раз в неделю пока >7 дней, затем раз в день (<=7 дней)
        self.assertEqual(mig.reminder_interval_days(30), 7)
        self.assertEqual(mig.reminder_interval_days(8), 7)
        self.assertEqual(mig.reminder_interval_days(7), 1)
        self.assertEqual(mig.reminder_interval_days(3), 1)
        self.assertEqual(mig.reminder_interval_days(0), 1)
        self.assertEqual(mig.reminder_interval_days(-2), 1)

        # Тихих часов и отложения больше нет
        self.assertFalse(hasattr(mig, "is_quiet_window_ok"))
        self.assertFalse(hasattr(mig, "snooze_reminder"))

        with tempfile.TemporaryDirectory() as tmp:
            state_file = os.path.join(tmp, "seal_notice.json")

            # Даже в 03:00 ночи напоминание разрешено
            ok, days_left = mig.should_send_reminder(datetime(2027, 1, 1, 3, 0), state_file=state_file)
            self.assertTrue(ok)
            self.assertEqual(days_left, 30)
            mig.mark_reminder_sent(date(2027, 1, 1), state_file=state_file)

            # При >7 дней повтор только через 7 дней (08.01)
            self.assertFalse(mig.should_send_reminder(datetime(2027, 1, 7, 12, 0), state_file=state_file)[0])
            self.assertTrue(mig.should_send_reminder(datetime(2027, 1, 8, 12, 0), state_file=state_file)[0])

            # При force=True (после рестарта) срабатывает даже в тот же день
            self.assertTrue(mig.should_send_reminder(datetime(2027, 1, 1, 18, 0), state_file=state_file, force=True)[0])

            # Когда осталась ровно неделя (24.01, days_left=7) -> раз в день
            mig.mark_reminder_sent(date(2027, 1, 24), state_file=state_file)
            self.assertFalse(mig.should_send_reminder(datetime(2027, 1, 24, 23, 0), state_file=state_file)[0])
            self.assertTrue(mig.should_send_reminder(datetime(2027, 1, 25, 2, 0), state_file=state_file)[0])

    def test_restart_prompt_fires_once_after_tg_ready_and_has_no_snooze_button(self):
        from plbot import playerokbot as pb_mod

        bot = pb_mod.PlayerokBot.__new__(pb_mod.PlayerokBot)
        bot.is_connected = True
        bot.logger = logging.getLogger("test.api_key_reminder")
        bot._last_api_key_reminder_check = 0.0
        bot._startup_api_key_reminder_sent = False
        bot._schedule_telegram_coroutine = MagicMock(side_effect=lambda coro: coro.close() if hasattr(coro, "close") else None)

        fake_tg = MagicMock()
        fake_tg.log_event = MagicMock(return_value="coro-placeholder")
        fake_cfg = {"playerok": {"api": {"api_key": "", "cookies": "token=abc"}}}

        with tempfile.TemporaryDirectory() as tmp:
            state_file = os.path.join(tmp, "notice.json")
            from core import api_key_migration as mig
            # Даже если уже отправляли сегодня, после рестарта должно отправиться 1 раз
            mig.mark_reminder_sent(state_file=state_file)

            with patch.object(mig, "SEAL_NOTICE_STATE_FILE", state_file), \
                 patch.object(pb_mod.sett, "get", return_value=fake_cfg), \
                 patch.object(pb_mod, "get_telegram_bot", return_value=fake_tg), \
                 patch.object(pb_mod, "get_telegram_bot_loop", return_value=None):
                # TG loop ещё не готов -> не отправляем и не помечаем отправленным
                bot._maybe_remind_api_key_migration()
                self.assertFalse(bot._startup_api_key_reminder_sent)
                fake_tg.log_event.assert_not_called()

            with patch.object(mig, "SEAL_NOTICE_STATE_FILE", state_file), \
                 patch.object(pb_mod.sett, "get", return_value=fake_cfg), \
                 patch.object(pb_mod, "get_telegram_bot", return_value=fake_tg), \
                 patch.object(pb_mod, "get_telegram_bot_loop", return_value=object()):
                # TG loop готов -> отправляет ровно 1 раз сразу после рестарта
                bot._maybe_remind_api_key_migration()
                self.assertTrue(bot._startup_api_key_reminder_sent)
                fake_tg.log_event.assert_called_once()
                # Повторный вызов в этом же запуске не спамит
                bot._maybe_remind_api_key_migration()
                fake_tg.log_event.assert_called_once()

    def test_reminder_content_and_prompts_without_removed_phrases(self):
        from core import api_key_migration as mig

        for days_left in (25, 7, 3, 0, -1):
            title, body = mig.build_reminder_content(days_left)
            self.assertIn("playerok.com/api-keys", body)
            self.assertNotIn("удалит ваше сообщение", body)
            self.assertNotIn("раздел ключей не открывается", body)
            self.assertTrue(title)

        enter_text = mig.seal_api_key_enter_prompt()
        self.assertIn("31.01.2027", enter_text)
        self.assertIn("plk_", enter_text)
        self.assertNotIn("раздел ключей не открывается", enter_text)
        self.assertNotIn("удалит ваше сообщение", enter_text)

        onboard_text = mig.seal_onboarding_prompt()
        self.assertIn("31.01.2027", onboard_text)
        self.assertIn("API-ключ", onboard_text)

    def test_new_user_onboarding_shows_api_key_choice_then_starts_dialog(self):
        import asyncio
        from tgbot.handlers import states_system as ss
        from tgbot import states

        fake_msg = MagicMock()
        fake_msg.from_user = pytypes.SimpleNamespace(id=12345)
        fake_state = MagicMock()
        captured = {}
        state_data = {}

        async def _set_state(st):
            captured["state"] = st

        async def _get_data():
            return dict(state_data)

        async def _set_data(d):
            state_data.clear()
            state_data.update(d)

        async def _throw(**kwargs):
            captured["throw"] = kwargs

        fake_state.set_state = _set_state
        fake_state.get_data = _get_data
        fake_state.set_data = _set_data

        # 1. Сначала экран выбора с кнопкой «Войти по API-ключу (рекомендуется)»
        buttons_created = []
        with patch.object(ss, "_set_recovery_dialog_active"), \
             patch.object(ss, "InlineKeyboardButton", side_effect=lambda **kw: buttons_created.append(kw) or kw), \
             patch.object(ss, "InlineKeyboardMarkup", side_effect=lambda **kw: kw), \
             patch.object(ss, "throw_float_message", side_effect=_throw):
            asyncio.run(ss._start_playerok_onboarding(fake_msg, fake_state))

        self.assertIsNone(captured["state"])
        self.assertIn("Playerok пока не подключён", captured["throw"]["text"])
        self.assertEqual(buttons_created[0]["callback_data"], ss.AUTH_ENTER_API_KEY_CB)
        self.assertIn("API-ключу", buttons_created[0]["text"])
        self.assertEqual(buttons_created[1]["callback_data"], ss.AUTH_ENTER_COOKIES_CB)

        # 2. После нажатия кнопки начинается диалог с запросом API-ключа
        fake_cb = MagicMock()
        fake_cb.from_user = pytypes.SimpleNamespace(id=12345)
        fake_cb.message = fake_msg
        with patch.object(ss, "_set_recovery_dialog_active"), \
             patch.object(ss, "throw_float_message", side_effect=_throw):
            asyncio.run(ss.callback_auth_enter_api_key(fake_cb, fake_state))

        self.assertIs(captured["state"], states.SystemStates.waiting_for_playerok_auth_api_key)
        self.assertIn("plk_", captured["throw"]["text"])


class TestUserManagementAddByIdAndOwnerProtection(unittest.TestCase):
    def test_owner_prefix_keyboard_and_kick_permissions(self):
        from tgbot.templates import settings_users as su
        from tgbot.callback_handlers import user_management as um

        fake_cfg = {
            "telegram": {
                "bot": {
                    "password_auth_enabled": True,
                    "signed_users": [100, 200, 300],
                }
            }
        }

        def _fake_edit(_name, mutator):
            mutator(fake_cfg)
            return fake_cfg

        with patch.object(su.sett, "get", side_effect=lambda _k: fake_cfg), \
             patch.object(um.sett, "edit", side_effect=_fake_edit):
            # 1. Текст: у первого пользователя префикс (Владелец), у остальных нет
            txt = su.settings_users_text()
            self.assertIn("👑 (Владелец) <code>100</code>", txt)
            self.assertIn("👤 <code>200</code>", txt)
            self.assertNotIn("(Владелец) <code>200</code>", txt)

            # 2. Клавиатура: есть кнопка добавления по ID, нет кнопки удаления владельца (100), есть 200 и 300
            kb_callbacks = []
            with patch.object(su, "InlineKeyboardButton", side_effect=lambda **kw: kb_callbacks.append(kw["callback_data"]) or kw):
                su.settings_users_kb()
            self.assertIn("add_user_by_id", kb_callbacks)
            self.assertNotIn("remove_user:100", kb_callbacks)
            self.assertIn("remove_user:200", kb_callbacks)
            self.assertIn("remove_user:300", kb_callbacks)

            # 3. Добавление по ID: валидация, дубликаты, владелец остаётся первым
            self.assertEqual(um.parse_user_ids_input("400, 500\n400"), [400, 500])
            with self.assertRaises(ValueError):
                um.parse_user_ids_input("@username")
            with self.assertRaises(ValueError):
                um.parse_user_ids_input("-123")
            with self.assertRaises(ValueError):
                um.parse_user_ids_input("")

            added, already = um.add_signed_users([200, 400, 500])
            self.assertEqual(added, [400, 500])
            self.assertEqual(already, [200])
            self.assertEqual(fake_cfg["telegram"]["bot"]["signed_users"], [100, 200, 300, 400, 500])
            self.assertEqual(su.get_owner_user_id(fake_cfg), 100)

            # 4. Подключённый пользователь (200) НЕ может кикнуть владельца (100)
            with self.assertRaises(ValueError) as ctx_owner:
                um.remove_signed_user(100, actor_id=200)
            self.assertIn("владельца", str(ctx_owner.exception).lower())

            # 5. Пользователь НЕ может кикнуть самого себя
            with self.assertRaises(ValueError) as ctx_self:
                um.remove_signed_user(200, actor_id=200)
            self.assertIn("самого себя", str(ctx_self.exception).lower())

            # 6. Подключённый пользователь (200) МОЖЕТ кикнуть другого подключённого (300)
            um.remove_signed_user(300, actor_id=200)
            self.assertEqual(fake_cfg["telegram"]["bot"]["signed_users"], [100, 200, 400, 500])

            # 7. Владелец (100) МОЖЕТ кикнуть подключённого пользователя (200)
            um.remove_signed_user(200, actor_id=100)
            self.assertEqual(fake_cfg["telegram"]["bot"]["signed_users"], [100, 400, 500])


class TestOneClickDeliveryRetry(unittest.TestCase):
    def _make_bare_bot(self):
        from plbot.playerokbot import PlayerokBot

        bot = PlayerokBot.__new__(PlayerokBot)
        bot.is_connected = True
        bot.account = MagicMock()
        bot.logger = logging.getLogger("test.retry")
        bot.send_message = MagicMock(return_value=MagicMock(id="msg-new"))
        bot._find_sent_message = MagicMock(return_value=None)
        return bot

    def test_delivery_history_update_and_retry_with_dedup(self):
        from plbot import delivery_history as dh

        with tempfile.TemporaryDirectory() as tmp:
            hist_file = os.path.join(tmp, "delivery_history.json")
            img_file = os.path.join(tmp, "pic.png")
            with open(img_file, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\n")

            with patch.object(dh, "HISTORY_FILE", hist_file), \
                 patch("plbot.playerokbot.existing_image_paths", side_effect=lambda refs: [p for p in refs if os.path.exists(p)]):
                rec = dh.add_record(
                    buyer="buyer1",
                    item_name="Steam Key",
                    deal_id="deal-100",
                    chat_id="chat-100",
                    kind="static",
                    status=dh.STATUS_FAILED,
                    message="Ваш ключ: ABC-123",
                    images=[img_file],
                    delivery_format="",
                )
                self.assertEqual(rec["images"], [img_file])
                rec_id = rec["id"]

                # 1. Антидубль: сообщение уже найдено в чате -> повторная отправка НЕ вызывается
                bot = self._make_bare_bot()
                bot._find_sent_message.return_value = MagicMock(id="msg-existing")
                res = bot.retry_delivery_record(rec_id)
                self.assertTrue(res["ok"])
                self.assertTrue(res["already_in_chat"])
                bot.send_message.assert_not_called()
                self.assertEqual(dh.get_record(rec_id)["status"], dh.STATUS_SENT)

                # 2. Повторный клик по уже выданной записи -> already_sent=True
                res_again = bot.retry_delivery_record(rec_id)
                self.assertTrue(res_again["ok"])
                self.assertTrue(res_again["already_sent"])
                bot.send_message.assert_not_called()

                # 3. Запись только с картинками (без дубля) -> отправляет text=None и images=[img_file]
                rec_img = dh.add_record(
                    buyer="buyer2",
                    item_name="QR Card",
                    deal_id="deal-101",
                    chat_id="chat-101",
                    kind="static",
                    status=dh.STATUS_FAILED,
                    message="🖼 Только картинки (1 шт.)",
                    images=[img_file],
                )
                bot2 = self._make_bare_bot()
                res2 = bot2.retry_delivery_record(rec_img["id"])
                self.assertTrue(res2["ok"])
                self.assertFalse(res2["already_in_chat"])
                bot2.send_message.assert_called_once_with("chat-101", None, images=[img_file])
                self.assertEqual(dh.get_record(rec_img["id"])["status"], dh.STATUS_SENT)

    def test_manual_delivery_renders_multi_template(self):
        from plbot import delivery_history as dh

        with tempfile.TemporaryDirectory() as tmp:
            hist_file = os.path.join(tmp, "delivery_history.json")
            with patch.object(dh, "HISTORY_FILE", hist_file), \
                 patch("plbot.playerokbot.existing_image_paths", return_value=[]):
                rec = dh.add_record(
                    buyer="Alice",
                    item_name="Promo Code",
                    item_price=250,
                    deal_id="deal-200",
                    chat_id="chat-200",
                    kind="multi",
                    status=dh.STATUS_OUT_OF_STOCK,
                    message="",
                    delivery_format="Привет, {username}! Код для {deal_item_name}: {good}",
                )
                bot = self._make_bare_bot()
                res = bot.manual_deliver_for_record(rec["id"], "SEAL-777")
                self.assertTrue(res["ok"])
                expected_text = "Привет, Alice! Код для Promo Code: SEAL-777"
                self.assertEqual(res["sent_text"], expected_text)
                bot.send_message.assert_called_once_with("chat-200", expected_text, images=None)

                updated = dh.get_record(rec["id"])
                self.assertEqual(updated["status"], dh.STATUS_SENT)
                self.assertEqual(updated["good"], "SEAL-777")
                self.assertEqual(updated["message"], expected_text)
                self.assertTrue(updated["retried_manual"])


class TestParserAndDealRevenue(unittest.TestCase):
    def setUp(self):
        from plbot.deal_revenue import reset_observed_net_ratio
        reset_observed_net_ratio()

    def tearDown(self):
        from plbot.deal_revenue import reset_observed_net_ratio
        reset_observed_net_ratio()

    def test_parser_preserves_transaction_deal_id_and_item_priority_price(self):
        from playerokapi import parser
        from playerokapi.enums import PriorityTypes

        tx = parser.transaction({
            "id": "tx-1",
            "operation": "SELL",
            "direction": "IN",
            "status": "CONFIRMED",
            "value": 800,
            "fee": 200,
            "createdAt": "2026-12-25T10:00:00Z",
            "props": {"dealId": "deal-abc", "fee": 20},
        })
        self.assertEqual(tx.deal_id, "deal-abc")
        self.assertEqual(tx.value, 800)

        # item_deal с __typename="MyItem" обязан сохранить priority и priority_price
        deal = parser.item_deal({
            "id": "deal-abc",
            "status": "PAID",
            "createdAt": "2026-12-25T10:00:00Z",
            "transaction": {
                "id": "tx-1",
                "operation": "SELL",
                "direction": "IN",
                "status": "CONFIRMED",
                "value": 800,
                "createdAt": "2026-12-25T10:00:00Z",
            },
            "item": {
                "__typename": "MyItem",
                "id": "item-1",
                "name": "Premium Lot",
                "price": 1000,
                "rawPrice": 1000,
                "priority": "PREMIUM",
                "priorityPrice": 79,
                "feeMultiplier": 0.8,
            },
        })
        self.assertEqual(deal.item.priority, PriorityTypes.PREMIUM)
        self.assertEqual(deal.item.priority_price, 79)

        # Обычный parser.item() тоже должен сохранять priority и priority_price
        plain_item = parser.item({
            "id": "item-2",
            "name": "Regular Lot",
            "price": 500,
            "priority": "PREMIUM",
            "priorityPrice": 49,
        })
        self.assertEqual(plain_item.priority, PriorityTypes.PREMIUM)
        self.assertEqual(plain_item.priority_price, 49)

    def test_resolve_deal_revenue_priority_and_premium_cost(self):
        from playerokapi.enums import PriorityTypes
        from plbot.deal_revenue import (
            apply_fee_multiplier,
            extract_deal_premium_cost,
            fetch_sell_transactions_map,
            resolve_deal_revenue,
        )

        # Разные форматы fee_multiplier
        self.assertEqual(apply_fee_multiplier(1000, 0.8), 800.0)
        self.assertEqual(apply_fee_multiplier(1000, 0.2), 800.0)
        self.assertEqual(apply_fee_multiplier(1200, 1.2), 1000.0)
        self.assertEqual(apply_fee_multiplier(1000, 1.0), 1000.0)

        # 1. transaction.value имеет высший приоритет (+ запоминает observed_net_ratio = 0.85)
        deal_tx = pytypes.SimpleNamespace(
            id="d1",
            transaction=pytypes.SimpleNamespace(value=850),
            item=pytypes.SimpleNamespace(price=1000, priority=PriorityTypes.PREMIUM, priority_price=79),
        )
        self.assertEqual(resolve_deal_revenue(deal_tx), (850.0, "transaction"))
        self.assertEqual(extract_deal_premium_cost(deal_tx), 79.0)

        # 2. tx_map (SELL-транзакция по dealId)
        deal_map = pytypes.SimpleNamespace(
            id="d2",
            transaction=None,
            item=pytypes.SimpleNamespace(price=500, priority=PriorityTypes.DEFAULT, priority_price=79),
        )
        self.assertEqual(
            resolve_deal_revenue(deal_map, tx_by_deal={"d2": {"value": 410, "created_at": "2026-12-26T10:00:00Z"}}),
            (410.0, "tx_map"),
        )
        # DEFAULT приоритет -> расход на Премиум строго 0.0
        self.assertEqual(extract_deal_premium_cost(deal_map), 0.0)

        # 3. fee_multiplier (когда нет transaction и нет в tx_map)
        deal_fm = pytypes.SimpleNamespace(
            id="d3",
            transaction=None,
            item=pytypes.SimpleNamespace(price=1000, fee_multiplier=0.8),
        )
        self.assertEqual(resolve_deal_revenue(deal_fm), (800.0, "fee_multiplier"))

        # 4. observed_net_ratio используется как оценка, если fee_multiplier отсутствует
        deal_obs = pytypes.SimpleNamespace(
            id="d4",
            transaction=None,
            item=pytypes.SimpleNamespace(price=1000),
        )
        amt_obs, src_obs = resolve_deal_revenue(deal_obs)
        self.assertEqual(src_obs, "estimated")
        self.assertGreater(amt_obs, 800.0)  # между 820 и 850 (сглаженный 0.85 + 0.82)
        self.assertLess(amt_obs, 900.0)

        # 5. Без observed ratio и без fee_multiplier -> дефолт 20%
        from plbot.deal_revenue import reset_observed_net_ratio
        reset_observed_net_ratio()
        self.assertEqual(resolve_deal_revenue(deal_obs), (800.0, "estimated"))

        # 6. fetch_sell_transactions_map собирает страницы SELL-транзакций
        fake_acc = MagicMock()
        page1 = pytypes.SimpleNamespace(
            transactions=[
                pytypes.SimpleNamespace(deal_id="d10", value=320, created_at="2026-12-27T11:00:00Z"),
                pytypes.SimpleNamespace(deal_id=None, value=999, created_at="2026-12-27T10:00:00Z"),
            ],
            page_info=pytypes.SimpleNamespace(has_next_page=True, end_cursor="c1"),
        )
        page2 = pytypes.SimpleNamespace(
            transactions=[
                pytypes.SimpleNamespace(deal_id="d11", value=640, created_at="2026-12-26T11:00:00Z"),
            ],
            page_info=pytypes.SimpleNamespace(has_next_page=False, end_cursor="c2"),
        )
        fake_acc.get_transactions.side_effect = [page1, page2]
        tx_map = fetch_sell_transactions_map(fake_acc, pause_seconds=0.0)
        self.assertEqual(set(tx_map.keys()), {"d10", "d11"})
        self.assertEqual(tx_map["d10"]["value"], 320.0)
        self.assertEqual(tx_map["d11"]["created_at"], "2026-12-26T11:00:00Z")

    def test_deal_formatter_shows_commission_and_premium(self):
        from playerokapi.enums import PriorityTypes
        from tgbot.utils.deal_formatter import format_deal_card_text

        deal = pytypes.SimpleNamespace(
            id="12345678-abcd",
            status=pytypes.SimpleNamespace(name="PAID"),
            created_at="2026-12-28T12:00:00Z",
            price=1000,
            user=pytypes.SimpleNamespace(username="buyer_x"),
            item=pytypes.SimpleNamespace(
                name="Super Lot",
                price=1000,
                priority=PriorityTypes.PREMIUM,
                priority_price=79,
                category=pytypes.SimpleNamespace(name="Keys"),
                game=pytypes.SimpleNamespace(name="Steam"),
            ),
            transaction=pytypes.SimpleNamespace(value=800),
            review=None,
            obtaining_fields=[],
            comment_from_buyer=None,
        )
        card = format_deal_card_text(deal)
        self.assertIn("800.00 ₽ (комиссия 200.00 ₽)", card)
        self.assertIn("⭐ <b>Премиум:</b> 79.00 ₽", card)


class TestStatsPremiumAndWeeklyFix(unittest.TestCase):
    def setUp(self):
        from plbot import stats as st

        self._orig_stats = st._stats
        self._orig_file = st.STATS_FILE
        self._tmp = tempfile.TemporaryDirectory()
        st.STATS_FILE = os.path.join(self._tmp.name, "stats.json")
        st._stats = st.Stats(
            bot_launch_time=datetime(2026, 12, 1, 10, 0),
            month_started_at=datetime(2026, 12, 1, 0, 0),
            month_key="2026-12",
            sales_total_count=0,
            reviews_total_count=0,
            refund_total_count=0,
            sales_total_sum=0.0,
            refund_total_sum=0.0,
            raises_total_sum=0.0,
            sales_month_count=0,
            reviews_month_count=0,
            refund_month_count=0,
            sales_month_sum=0.0,
            refund_month_sum=0.0,
            raises_month_sum=0.0,
            premium_total_sum=0.0,
            premium_month_sum=0.0,
            daily_started_at=None,
            hours_started_at=datetime(2026, 12, 28, 0, 0),
            daily={},
        )

    def tearDown(self):
        from plbot import stats as st

        st._stats = self._orig_stats
        st.STATS_FILE = self._orig_file
        self._tmp.cleanup()

    def test_premium_deduction_in_net_and_chart_series(self):
        from plbot import stats as st

        fixed_now = datetime(2026, 12, 28, 15, 30)  # Понедельник
        with patch.object(st, "msk_now", return_value=fixed_now):
            st.record_new_deal(800.0, item_name="VIP Pack", premium_cost=79.0)
            st.record_new_deal(400.0, item_name="Basic Pack", premium_cost=0.0)
            st.record_refund(100.0)
            st.record_raise(50.0)

            s = st.get_stats()
            self.assertEqual(s.sales_total_sum, 1200.0)
            self.assertEqual(s.premium_total_sum, 79.0)
            self.assertEqual(s.premium_month_sum, 79.0)

            summary = st.summarize_days(["2026-12-28"])
            self.assertEqual(summary["sales_count"], 2)
            self.assertEqual(summary["sales_sum"], 1200.0)
            self.assertEqual(summary["refund_sum"], 100.0)
            self.assertEqual(summary["premium_sum"], 79.0)
            self.assertEqual(summary["raises_sum"], 50.0)
            # 1200 - 100 - 79 - 50 = 971
            self.assertEqual(summary["net_sum"], 971.0)
            self.assertEqual(summary["best_day"], {"date": "2026-12-28", "sum": 1200.0, "count": 2})

            # Почасовой график "today" учитывает premium и refund в net, но отдельной линии premium нет
            series_today = st.chart_series("today")
            self.assertNotIn("premium", series_today["metrics"])
            self.assertEqual(series_today["metrics"]["count"][15], 2)
            self.assertEqual(series_today["metrics"]["sum"][15], 1200.0)
            self.assertEqual(series_today["metrics"]["raises"][15], 50.0)
            self.assertEqual(series_today["metrics"]["net"][15], 971.0)

    def test_weekly_stats_daily_started_at_clamp_and_calweek_vs_week(self):
        from plbot import stats as st
        from tgbot.templates import stats as stats_templ

        # Имитируем журнал за 6 дней (23.12..28.12), но daily_started_at сбился на "сегодня" (28.12)
        fixed_monday = datetime(2026, 12, 28, 12, 0)
        st._stats.daily_started_at = fixed_monday
        for offset, (cnt, val, prem) in enumerate([(2, 500.0, 49.0), (1, 300.0, 0.0), (3, 900.0, 79.0)]):
            day_key = (fixed_monday.date() - timedelta(days=5 - offset)).isoformat()  # 23.12, 24.12, 25.12
            day = st._empty_day()
            day["sales_count"] = cnt
            day["sales_sum"] = val
            day["premium_sum"] = prem
            st._stats.daily[day_key] = day
        day_mon = st._empty_day()
        day_mon["sales_count"] = 1
        day_mon["sales_sum"] = 200.0
        st._stats.daily["2026-12-28"] = day_mon

        with patch.object(st, "msk_now", return_value=fixed_monday):
            # ensure_month_window и chart_series("week") обязаны вернуть daily_started_at к 2026-12-23
            st.ensure_month_window()
            self.assertEqual(st._stats.daily_started_at.date(), date(2026, 12, 23))

            week_series = st.chart_series("week")
            # 22.12 — раньше самой ранней записи (None), 23.12..28.12 — реальные числа!
            self.assertEqual(len(week_series["labels"]), 7)
            self.assertNotIn("premium", week_series["metrics"])
            self.assertIsNone(week_series["metrics"]["sum"][0])  # 22.12
            self.assertEqual(week_series["metrics"]["sum"][1], 500.0)  # 23.12
            self.assertEqual(week_series["metrics"]["net"][1], 451.0)
            self.assertEqual(week_series["metrics"]["sum"][6], 200.0)  # 28.12

            # В понедельник calweek — 1 день (28.12), week — 7 дней (22.12..28.12)
            self.assertEqual(st.period_days("calweek", fixed_monday.date()), ["2026-12-28"])
            self.assertEqual(len(st.period_days("week", fixed_monday.date())), 7)
            self.assertEqual(st.format_period_range("calweek", fixed_monday.date()), "28.12.2026")
            self.assertEqual(st.format_period_range("week", fixed_monday.date()), "22.12 — 28.12.2026")

            # Текст статистики показывает «С понедельника (28.12.2026, 1 дн.)», Премиум и Чистыми
            with patch.object(stats_templ, "_get_balance_info", return_value=("1000.00", "500.00")):
                txt_cal = stats_templ.stats_text("calweek")
                self.assertIn("С понедельника (28.12.2026, 1 дн.)", txt_cal)
                self.assertIn("Расходы на Премиум", txt_cal)
                self.assertIn("Чистыми", txt_cal)

                txt_week = stats_templ.stats_text("week")
                self.assertIn("За 7 дней (22.12 — 28.12.2026)", txt_week)
                self.assertIn("128.00", txt_week)  # 49 + 79 Премиум
                self.assertIn("1772.00", txt_week)  # 1900 - 128 Чистыми


class TestProductStatsCommissionPremiumAndReimport(unittest.TestCase):
    def setUp(self):
        from plbot import product_stats as ps
        from plbot.deal_revenue import reset_observed_net_ratio

        reset_observed_net_ratio()
        self._orig_file = ps.PRODUCT_STATS_FILE
        self._orig_data = ps._data
        self._orig_index = ps._by_key
        self._orig_prune_day = ps._last_prune_day
        self._tmp = tempfile.TemporaryDirectory()
        ps.PRODUCT_STATS_FILE = os.path.join(self._tmp.name, "product_stats.json")
        ps._data = None
        ps._by_key = {}
        ps._last_prune_day = None

    def tearDown(self):
        from plbot import product_stats as ps
        from plbot.deal_revenue import reset_observed_net_ratio

        if ps._save_timer is not None:
            ps._save_timer.cancel()
            ps._save_timer = None
        ps._dirty = False
        reset_observed_net_ratio()
        ps.PRODUCT_STATS_FILE = self._orig_file
        ps._data = self._orig_data
        ps._by_key = self._orig_index
        ps._last_prune_day = self._orig_prune_day
        self._tmp.cleanup()

    def test_product_summary_and_chart_deduct_premium(self):
        from plbot import product_stats as ps

        when = datetime(2026, 12, 27, 14, 0)
        with patch.object(ps, "msk_now", return_value=datetime(2026, 12, 28, 12, 0)):
            ps.record_sale("d1", "Gold Pack", 800.0, buyer="u1", when=when, premium_cost=79.0)
            ps.record_sale("d2", "Gold Pack", 800.0, buyer="u2", when=when, premium_cost=79.0)
            ps.record_refund("d2", "Gold Pack", 800.0)
            ps.record_raise("Gold Pack", 40.0)

            rows = ps.list_products()
            self.assertEqual(len(rows), 1)
            pid = rows[0]["id"]

            summary = ps.product_summary(pid)
            self.assertEqual(summary["sum"], 1600.0)
            self.assertEqual(summary["refund_sum"], 800.0)
            self.assertEqual(summary["premium_sum"], 158.0)
            self.assertEqual(summary["raise_sum"], 40.0)
            # 1600 - 800 - 158 - 40 = 602
            self.assertEqual(summary["net"], 602.0)

            series = ps.product_chart_series(pid, "7d")
            self.assertNotIn("premium", series["metrics"])
            # 27.12 — предпоследний день в 7d (индекс 5 из 0..6)
            self.assertEqual(series["metrics"]["sum"][5], 1600.0)

            from tgbot.templates.product_stats import product_card_text
            card_txt = product_card_text(summary)
            self.assertIn("Расходы на Премиум", card_txt)
            self.assertIn("158", card_txt)

    def test_history_import_enriches_partial_deals_and_reimport_preserves_raises(self):
        from playerokapi.enums import PriorityTypes
        from plbot import product_stats as ps

        # Имитируем ответ get_deals (PartialItemDeal без transaction, createdAt и priorityPrice)
        partial_deals = [
            pytypes.SimpleNamespace(
                id="d-hist-1",
                status=pytypes.SimpleNamespace(name="CONFIRMED"),
                user=pytypes.SimpleNamespace(id="buyer-1", username="b1"),
                item=pytypes.SimpleNamespace(name="Mega Key", price=1000),
                transaction=None,
                review=None,
            ),
            pytypes.SimpleNamespace(
                id="d-hist-2",
                status=pytypes.SimpleNamespace(name="CONFIRMED"),
                user=pytypes.SimpleNamespace(id="buyer-2", username="b2"),
                item=pytypes.SimpleNamespace(name="Mega Key", price=500),
                transaction=None,
                review=None,
            ),
        ]
        # Полные сделки из get_deal возвращают transaction.value, priorityPrice и реальные даты
        full_deals = {
            "d-hist-1": pytypes.SimpleNamespace(
                id="d-hist-1",
                status=pytypes.SimpleNamespace(name="CONFIRMED"),
                created_at="2026-12-23T09:00:00Z",
                user=pytypes.SimpleNamespace(id="buyer-1", username="b1"),
                item=pytypes.SimpleNamespace(
                    name="Mega Key", price=1000, priority=PriorityTypes.PREMIUM, priority_price=79
                ),
                transaction=pytypes.SimpleNamespace(value=800),
                review=None,
            ),
            "d-hist-2": pytypes.SimpleNamespace(
                id="d-hist-2",
                status=pytypes.SimpleNamespace(name="CONFIRMED"),
                created_at="2026-12-26T09:00:00Z",
                user=pytypes.SimpleNamespace(id="buyer-2", username="b2"),
                item=pytypes.SimpleNamespace(
                    name="Mega Key", price=500, priority=PriorityTypes.DEFAULT, priority_price=0
                ),
                transaction=pytypes.SimpleNamespace(value=400),
                review=None,
            ),
        }

        fake_acc = MagicMock()
        fake_acc.id = "seller-me"
        fake_acc.get_transactions.return_value = pytypes.SimpleNamespace(
            transactions=[
                pytypes.SimpleNamespace(deal_id="d-hist-1", value=800, created_at="2026-12-23T09:00:00Z"),
                pytypes.SimpleNamespace(deal_id="d-hist-2", value=400, created_at="2026-12-26T09:00:00Z"),
            ],
            page_info=pytypes.SimpleNamespace(has_next_page=False, end_cursor="tx-end"),
        )
        fake_acc.get_deals.return_value = pytypes.SimpleNamespace(
            deals=partial_deals,
            page_info=pytypes.SimpleNamespace(has_next_page=False, end_cursor="deal-end"),
        )
        fake_acc.get_deal.side_effect = lambda did: full_deals[did]

        # Запишем поднятие до импорта, чтобы потом проверить его сохранность после reset_history_for_reimport
        ps.record_raise("Mega Key", 35.0)
        status = ps.run_history_import(fake_acc, sleep=lambda _s: None)
        self.assertEqual(status, ps.HISTORY_DONE)

        rows = ps.list_products()
        self.assertEqual(len(rows), 1)
        summary = ps.product_summary(rows[0]["id"])
        # Выручка после комиссии: 800 + 400 = 1200 (а не 1500!), Премиум = 79, поднятия = 35
        self.assertEqual(summary["sum"], 1200.0)
        self.assertEqual(summary["premium_sum"], 79.0)
        self.assertEqual(summary["raise_sum"], 35.0)
        self.assertEqual(summary["net"], 1086.0)  # 1200 - 79 - 35
        # Даты сохранились исторические (23.12 и 26.12), а не слиплись в один день!
        self.assertEqual(summary["first_at"].date(), date(2026, 12, 23))
        self.assertEqual(summary["last_at"].date(), date(2026, 12, 26))

        # Сброс истории для пересчёта очищает продажи, но сохраняет поднятия
        self.assertTrue(ps.reset_history_for_reimport())
        self.assertEqual(ps.products_count(), 0)
        self.assertEqual(ps.history_state()["status"], ps.HISTORY_PENDING)
        self.assertIn(ps.normalize_name("Mega Key"), ps._ensure_loaded()["raises"])


class TestChartsFourMetricsAndLayout(unittest.TestCase):
    def test_toggle_all_four_metrics_and_two_panel_layout(self):
        from core import charts
        from tgbot.callback_handlers import charts as charts_cb
        from tgbot.templates import charts_menu

        self.assertEqual(charts.MAX_METRICS, 4)
        self.assertNotIn("premium", charts.METRIC_STYLES)
        self.assertNotIn("premium", charts_menu.CHART_METRICS)
        self.assertEqual(charts.DEFAULT_PREFS["metrics"], ["count", "sum", "net"])

        prefs = {"metrics": ["count"], "show_account": True}
        # Нельзя выключить последнюю величину
        self.assertIsNotNone(charts.toggle_metric(prefs, "count"))

        # Включаем все 4 величины в произвольном порядке — порядок канонический
        for key in ("net", "raises", "sum"):
            self.assertIsNone(charts.toggle_metric(prefs, key))
        self.assertEqual(prefs["metrics"], ["count", "sum", "raises", "net"])

        # _layout() делит ровно на 2 панели: сверху шт, снизу все рублёвые
        metrics = [{"key": k, "values": [1, 2, 3]} for k in prefs["metrics"]]
        panels = charts._layout(metrics)
        self.assertEqual(len(panels), 2)
        self.assertEqual([m["key"] for m in panels[0]], ["count"])
        self.assertEqual([m["key"] for m in panels[1]], ["sum", "raises", "net"])

        # Только рублёвые -> 1 панель
        rub_panels = charts._layout([m for m in metrics if m["key"] != "count"])
        self.assertEqual(len(rub_panels), 1)
        self.assertEqual([m["key"] for m in rub_panels[0]], ["sum", "raises", "net"])

        # Подпись _totals() всегда добавляет продажи (шт), даже если count не выбран
        series = {
            "metrics": {
                "count": [2, 3],
                "sum": [800.0, 1200.0],
                "raises": [0.0, 50.0],
                "net": [721.0, 1150.0],
            }
        }
        totals_without_count = charts_cb._totals(series, ["sum", "net"])
        self.assertIn("Продажи: 5 шт", totals_without_count)
        self.assertIn("Выручка: 2 000 ₽", totals_without_count)
        self.assertIn("Чистыми: 1 871 ₽", totals_without_count)


class TestPluginZipUploadAndExport(unittest.TestCase):
    @staticmethod
    def _make_zip_bytes(entries: dict[str, bytes | str], symlink_name: str | None = None) -> bytes:
        import io
        import zipfile

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, content in entries.items():
                data = content.encode("utf-8") if isinstance(content, str) else content
                zf.writestr(name, data)
            if symlink_name:
                info = zipfile.ZipInfo(symlink_name)
                info.external_attr = (0o120777 << 16)
                zf.writestr(info, "/etc/passwd")
        return buf.getvalue()

    def test_export_roundtrip_update_flat_nested_and_single_file_zips(self):
        from pathlib import Path
        from core.plugins import install_plugin_zip
        from tgbot.callback_handlers.plugin_management import _cleanup_temp_dir, _prepare_plugin_artifact

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)

            # 1. Экспорт плагина-папки -> загрузка этого же .zip в другого бота (round-trip)
            src_plugins = tmp_path / "bot1_plugins"
            src_dir = src_plugins / "cool_plugin"
            (src_dir / "__pycache__").mkdir(parents=True)
            (src_dir / "__init__.py").write_text("NAME = 'Cool'\n", encoding="utf-8")
            (src_dir / "helper.py").write_text("X = 1\n", encoding="utf-8")
            (src_dir / "__pycache__" / "helper.cpython-312.pyc").write_bytes(b"\x00\x01")

            artifact_path, artifact_name, export_tmp = _prepare_plugin_artifact(src_dir)
            try:
                self.assertEqual(artifact_name, "cool_plugin.zip")
                zip_bytes = artifact_path.read_bytes()
            finally:
                _cleanup_temp_dir(export_tmp)

            dst_plugins = tmp_path / "bot2_plugins"
            res = install_plugin_zip(zip_bytes, artifact_name, dst_plugins)
            self.assertEqual(res["kind"], "folder")
            self.assertEqual(res["name"], "cool_plugin")
            self.assertFalse(res["replaced"])
            self.assertTrue((dst_plugins / "cool_plugin" / "__init__.py").is_file())
            self.assertTrue((dst_plugins / "cool_plugin" / "helper.py").is_file())
            # __pycache__ не должен попасть в экспорт/установку, и .zip не остаётся в plugins/
            self.assertFalse((dst_plugins / "cool_plugin" / "__pycache__").exists())
            self.assertFalse((dst_plugins / "cool_plugin.zip").exists())

            # 2. Повторная загрузка обновлённой версии атомарно заменяет старую папку
            (dst_plugins / "cool_plugin" / "stale_old.py").write_text("OLD = True\n", encoding="utf-8")
            updated_zip = self._make_zip_bytes({
                "cool_plugin/__init__.py": "NAME = 'Cool v2'\n",
                "cool_plugin/new_mod.py": "Y = 2\n",
            })
            res_upd = install_plugin_zip(updated_zip, "cool_plugin.zip", dst_plugins)
            self.assertTrue(res_upd["replaced"])
            self.assertFalse((dst_plugins / "cool_plugin" / "stale_old.py").exists())
            self.assertTrue((dst_plugins / "cool_plugin" / "new_mod.py").is_file())
            self.assertIn("v2", (dst_plugins / "cool_plugin" / "__init__.py").read_text(encoding="utf-8"))

            # 3. Плоский ZIP (__init__.py прямо в корне) — имя берётся из имени архива с нормализацией
            flat_zip = self._make_zip_bytes({
                "__init__.py": "NAME = 'Flat'\n",
                "sub/mod.py": "Z = 3\n",
                "__MACOSX/._init": "junk",
                ".DS_Store": "junk",
            })
            res_flat = install_plugin_zip(flat_zip, "my-flat plugin.zip", dst_plugins)
            self.assertEqual(res_flat["kind"], "folder")
            self.assertEqual(res_flat["name"], "my_flat_plugin")
            self.assertTrue((dst_plugins / "my_flat_plugin" / "__init__.py").is_file())
            self.assertTrue((dst_plugins / "my_flat_plugin" / "sub" / "mod.py").is_file())

            # 4. Двойная обёртка (например, архив с GitHub: repo-main/nested_plug/__init__.py)
            nested_zip = self._make_zip_bytes({
                "repo-main/nested_plug/__init__.py": "NAME = 'Nested'\n",
                "repo-main/nested_plug/core.py": "A = 1\n",
                "repo-main/README.md": "readme",
            })
            res_nested = install_plugin_zip(nested_zip, "repo-main.zip", dst_plugins)
            self.assertEqual(res_nested["kind"], "folder")
            self.assertEqual(res_nested["name"], "nested_plug")
            self.assertTrue((dst_plugins / "nested_plug" / "__init__.py").is_file())

            # 5. Одиночный .py файл внутри .zip
            single_zip = self._make_zip_bytes({"solo_plugin.py": "NAME = 'Solo'\n"})
            res_single = install_plugin_zip(single_zip, "solo_plugin.zip", dst_plugins)
            self.assertEqual(res_single["kind"], "file")
            self.assertEqual(res_single["name"], "solo_plugin.py")
            self.assertTrue((dst_plugins / "solo_plugin.py").is_file())

    def test_zip_security_and_telegram_upload_handler(self):
        import asyncio
        from pathlib import Path
        from core.plugins import install_plugin_zip
        from tgbot.handlers import states_plugins as sp

        with tempfile.TemporaryDirectory() as tmp:
            dst_plugins = Path(tmp) / "plugins"

            # Невалидный ZIP
            with self.assertRaises(ValueError):
                install_plugin_zip(b"not a zip", "broken.zip", dst_plugins)

            # Zip-slip (../ и абсолютный путь)
            with self.assertRaises(ValueError):
                install_plugin_zip(self._make_zip_bytes({"../evil.py": "x"}), "evil.zip", dst_plugins)
            with self.assertRaises(ValueError):
                install_plugin_zip(self._make_zip_bytes({"/etc/evil.py": "x"}), "evil2.zip", dst_plugins)

            # Симлинк внутри ZIP
            with self.assertRaises(ValueError):
                install_plugin_zip(
                    self._make_zip_bytes({"p/__init__.py": "x"}, symlink_name="p/link"),
                    "sym.zip",
                    dst_plugins,
                )

            # ZIP без __init__.py и без одиночного плагина
            with self.assertRaises(ValueError):
                install_plugin_zip(self._make_zip_bytes({"notes.txt": "hello"}), "notes.zip", dst_plugins)

            # E2E через Telegram-хендлер handler_waiting_for_plugin_file
            valid_zip = self._make_zip_bytes({
                "tg_plug/__init__.py": "NAME = 'TG Plug'\n",
                "tg_plug/worker.py": "OK = True\n",
            })
            fake_msg = MagicMock()
            fake_msg.document = pytypes.SimpleNamespace(file_id="f1", file_name="tg_plug.zip")

            async def _get_file(_fid):
                return pytypes.SimpleNamespace(file_path="remote/tg_plug.zip")

            async def _download_file(_fp):
                return valid_zip

            fake_msg.bot.get_file = _get_file
            fake_msg.bot.download_file = _download_file

            fake_state = MagicMock()
            captured = {"state": "initial", "texts": []}

            async def _get_data():
                return {"last_page": 0}

            async def _set_state(st):
                captured["state"] = st

            async def _throw(**kwargs):
                captured["texts"].append(kwargs.get("text", ""))
                return fake_msg

            fake_state.get_data = _get_data
            fake_state.set_state = _set_state

            with patch.object(sp.paths, "PLUGINS_DIR", str(dst_plugins)), \
                 patch.object(sp, "throw_float_message", side_effect=_throw):
                asyncio.run(sp.handler_waiting_for_plugin_file(fake_msg, fake_state))

            self.assertIsNone(captured["state"])
            self.assertTrue((dst_plugins / "tg_plug" / "__init__.py").is_file())
            self.assertFalse((dst_plugins / "tg_plug.zip").exists())
            self.assertIn("tg_plug/", captured["texts"][-1])


class TestConfigBackupZipAndDualExport(unittest.TestCase):
    def _populate_fake_bot_dirs(self, base_dir):
        from pathlib import Path
        import json

        settings_dir = Path(base_dir) / "bot_settings"
        storage_dir = Path(base_dir) / "storage"
        cache_dir = Path(base_dir) / "cache"
        (settings_dir / "chat_images").mkdir(parents=True)
        (storage_dir / "plugins" / "plug_a").mkdir(parents=True)
        (storage_dir / "plugins" / "plug_empty").mkdir(parents=True)
        cache_dir.mkdir(parents=True)

        # config.json с machine-specific секцией telegram + обычные настройки
        (settings_dir / "config.json").write_text(
            json.dumps({
                "telegram": {"api": {"token": "LOCAL_TG_TOKEN"}},
                "playerok": {"api": {"api_key": "plk_secret"}},
            }, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        # Достаточно большой повторяемый JSON, чтобы .json хорошо сжимался в .zip
        (settings_dir / "auto_deliveries.json").write_text(
            json.dumps([{"keyphrases": [f"item_{i}"], "message": "Hello " * 30} for i in range(60)]),
            encoding="utf-8",
        )
        # Бинарная картинка (не сжимается как JPEG/PNG, в JSON раздувается на +33% base64)
        fake_png = os.urandom(8192)
        (settings_dir / "chat_images" / "banner.png").write_bytes(fake_png)
        (storage_dir / "plugins" / "plug_a" / "state.json").write_text('{"ok": true}', encoding="utf-8")
        return settings_dir, storage_dir, cache_dir, fake_png

    def test_lossless_zip_roundtrip_cli_converter_and_multiformat_load(self):
        import gzip
        import io
        import json
        import zipfile
        from pathlib import Path
        from core import config_backup as cb

        with tempfile.TemporaryDirectory() as tmp:
            settings_dir, storage_dir, cache_dir, fake_png = self._populate_fake_bot_dirs(tmp)
            cfg_file = settings_dir / "config.json"

            with patch.object(cb.paths, "BOT_SETTINGS_DIR", str(settings_dir)), \
                 patch.object(cb.paths, "STORAGE_DIR", str(storage_dir)), \
                 patch.object(cb.paths, "CACHE_DIR", str(cache_dir)), \
                 patch.object(cb.paths, "CONFIG_FILE", str(cfg_file)):
                payload = cb.create_backup_payload(include_images=True)
                json_path = cb.save_backup_payload_to_file(payload, "test_json")
                zip_path = cb.save_backup_payload_to_zip(payload, "test_zip")

                json_bytes = Path(json_path).read_bytes()
                zip_bytes = Path(zip_path).read_bytes()
                # Нативный .zip заметно компактнее несжатого .json
                self.assertLess(len(zip_bytes), len(json_bytes))

                # 1. Загрузка из нативного v2 .zip -> байт-в-байт совпадает с оригиналом
                loaded_zip = cb.load_backup_payload(zip_bytes)
                self.assertTrue(cb.validate_backup_payload(loaded_zip)[0])
                self.assertEqual(
                    cb._decode_entry(loaded_zip["bot_settings"]["chat_images/banner.png"]),
                    fake_png,
                )
                self.assertIn("plug_empty", loaded_zip["plugins_storage"])

                # 2. Загрузка из .json.gz
                gz_bytes = gzip.compress(json_bytes)
                loaded_gz = cb.load_backup_payload(gz_bytes)
                self.assertTrue(cb.validate_backup_payload(loaded_gz)[0])

                # 3. Загрузка из вручную запакованного .zip с одним .json внутри
                manual_buf = io.BytesIO()
                with zipfile.ZipFile(manual_buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                    zf.writestr("seal_config_backup_old.json", json_bytes)
                loaded_manual_zip = cb.load_backup_payload(manual_buf.getvalue())
                self.assertTrue(cb.validate_backup_payload(loaded_manual_zip)[0])

                # 4. CLI-конвертер convert_backup_json_to_zip
                out_zip, orig_sz, zip_sz = cb.convert_backup_json_to_zip(json_path)
                self.assertEqual(orig_sz, len(json_bytes))
                self.assertLess(zip_sz, orig_sz)
                self.assertTrue(cb.validate_backup_payload(cb.load_backup_payload(Path(out_zip).read_bytes()))[0])

                # 5. По умолчанию при применении из .zip чувствительные секции НЕ переносятся,
                #    а при включении transfer_playerok_auth=True API-ключ переносится (токен TG никогда не переносится).
                (settings_dir / "chat_images" / "banner.png").unlink()
                (settings_dir / "config.json").write_text(
                    json.dumps({"telegram": {"api": {"token": "NEW_MACHINE_TG_TOKEN"}}}),
                    encoding="utf-8",
                )
                cb.apply_backup_payload(loaded_zip)
                self.assertEqual((settings_dir / "chat_images" / "banner.png").read_bytes(), fake_png)
                restored_cfg_default = json.loads((settings_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(restored_cfg_default["telegram"]["api"]["token"], "NEW_MACHINE_TG_TOKEN")
                self.assertEqual(restored_cfg_default.get("playerok", {}).get("api", {}).get("api_key", ""), "")

                cb.apply_backup_payload(
                    loaded_zip,
                    cb.BackupRestoreOptions(transfer_playerok_auth=True),
                )
                restored_cfg = json.loads((settings_dir / "config.json").read_text(encoding="utf-8"))
                self.assertEqual(restored_cfg["telegram"]["api"]["token"], "NEW_MACHINE_TG_TOKEN")
                self.assertEqual(restored_cfg["playerok"]["api"]["api_key"], "plk_secret")

                # 6. Защита от zip-slip в ZIP backup
                evil_buf = io.BytesIO()
                with zipfile.ZipFile(evil_buf, "w") as zf:
                    zf.writestr("../escape.json", "{}")
                with self.assertRaises(ValueError):
                    cb.load_backup_payload(evil_buf.getvalue())

    def test_dual_export_above_limit_and_telegram_handlers(self):
        import asyncio
        from pathlib import Path
        from core import config_backup as cb
        from tgbot.callback_handlers import config_backup as cb_handler
        from tgbot.handlers import states_config_backup as scb
        from tgbot import states

        with tempfile.TemporaryDirectory() as tmp:
            settings_dir, storage_dir, cache_dir, _ = self._populate_fake_bot_dirs(tmp)
            cfg_file = settings_dir / "config.json"

            with patch.object(cb.paths, "BOT_SETTINGS_DIR", str(settings_dir)), \
                 patch.object(cb.paths, "STORAGE_DIR", str(storage_dir)), \
                 patch.object(cb.paths, "CACHE_DIR", str(cache_dir)), \
                 patch.object(cb.paths, "CONFIG_FILE", str(cfg_file)):
                # Случай 1: .json укладывается в лимит -> отдаётся только .json
                res_small = cb.export_backup_files("small", limit=10 * 1024 * 1024)
                try:
                    self.assertFalse(res_small.primary_is_zip)
                    self.assertTrue(res_small.primary_path.endswith(".json"))
                    self.assertIsNone(res_small.extra_json_path)
                finally:
                    res_small.cleanup()

                # Случай 2: .json > limit, но .zip (с картинками) <= limit -> отдаётся И .zip, И .json
                res_both = cb.export_backup_files("both", limit=15000, upload_limit=10 * 1024 * 1024)
                try:
                    self.assertTrue(res_both.primary_is_zip)
                    self.assertTrue(res_both.primary_path.endswith(".zip"))
                    self.assertIsNotNone(res_both.extra_json_path)
                    self.assertTrue(res_both.extra_json_path.endswith(".json"))
                    self.assertEqual(cb.backup_images_excluded(res_both.primary_payload), 0)

                    # Проверяем отправку обоих документов через _send_exported_backup
                    sent_docs = []
                    fake_msg = MagicMock()

                    async def _ans_doc(**kwargs):
                        sent_docs.append(kwargs)

                    fake_msg.answer_document = _ans_doc
                    asyncio.run(cb_handler._send_exported_backup(fake_msg, res_both))
                    self.assertEqual(len(sent_docs), 2)

                    # Проверяем приём этого же .zip в handler_waiting_for_config_backup_file
                    zip_data = Path(res_both.primary_path).read_bytes()
                    upload_msg = MagicMock()
                    upload_msg.document = pytypes.SimpleNamespace(
                        file_id="doc1",
                        file_name="seal_config_backup.zip",
                        file_size=len(zip_data),
                    )

                    async def _get_file(_fid):
                        return pytypes.SimpleNamespace(file_path="remote/backup.zip")

                    async def _dl(_fp):
                        return zip_data

                    upload_msg.bot.get_file = _get_file
                    upload_msg.bot.download_file = _dl

                    fake_state = MagicMock()
                    st_box = {"data": {}, "state": None}

                    async def _get_data():
                        return dict(st_box["data"])

                    async def _upd_data(**kw):
                        st_box["data"].update(kw)

                    async def _set_st(s):
                        st_box["state"] = s

                    async def _throw(**_kw):
                        pass

                    fake_state.get_data = _get_data
                    fake_state.update_data = _upd_data
                    fake_state.set_state = _set_st

                    with patch.object(scb, "throw_float_message", side_effect=_throw):
                        asyncio.run(scb.handler_waiting_for_config_backup_file(upload_msg, fake_state))

                    self.assertIs(st_box["state"], states.ConfigBackupStates.waiting_for_restore_confirmation)
                    pending = st_box["data"].get("config_backup_pending_path")
                    self.assertTrue(pending and os.path.exists(pending))
                    # По умолчанию все 3 переключателя выключены
                    self.assertEqual(
                        st_box["data"].get("config_backup_restore_options"),
                        {
                            "transfer_playerok_auth": False,
                            "transfer_playerok_proxy": False,
                            "transfer_telegram_settings": False,
                        },
                    )
                    os.remove(pending)
                finally:
                    res_both.cleanup()
                self.assertFalse(os.path.exists(res_both.primary_path))
                self.assertFalse(os.path.exists(res_both.extra_json_path))

                # Случай 3: даже .zip с картинками > limit -> .zip пересобирается без картинок, а .json тоже прикладывается
                res_strip = cb.export_backup_files("strip", limit=4000, upload_limit=10 * 1024 * 1024)
                try:
                    self.assertTrue(res_strip.primary_is_zip)
                    self.assertGreater(cb.backup_images_excluded(res_strip.primary_payload), 0)
                    self.assertIsNotNone(res_strip.extra_json_path)
                    self.assertTrue(res_strip.extra_json_path.endswith(".json"))
                finally:
                    res_strip.cleanup()

    def test_selective_backup_export_restore_options_and_tg_toggles(self):
        import asyncio
        import json
        from core import config_backup as cb
        from tgbot.callback_handlers import config_backup as cb_handler
        from tgbot.templates import config_backup as cb_templ

        with tempfile.TemporaryDirectory() as tmp:
            settings_dir, storage_dir, cache_dir, _ = self._populate_fake_bot_dirs(tmp)
            cfg_file = settings_dir / "config.json"

            # --- 1. Проверяем экспорт: токен TG вырезается, но signed_users, прокси TG и Playerok сохраняются ---
            source_cfg = {
                "activation_code": "ACT-SRC",
                "telegram": {
                    "api": {
                        "token": "SECRET_SRC_BOT_TOKEN",
                        "mode": "proxy",
                        "proxy": "socks5://tg-src:1080",
                        "custom_api_url": "",
                        "auto_fallback": False,
                    },
                    "bot": {
                        "password": "src_password",
                        "password_auth_enabled": False,
                        "signed_users": [222, 333],
                    },
                },
                "playerok": {
                    "api": {
                        "api_key": "",
                        "token": "src_cookie_token",
                        "cookies": "token=src_cookies",
                        "user_id": "u_src",
                        "username": "src_user",
                        "user_agent": "SrcUA",
                        "proxy": "http://pl-src-proxy:8080",
                        "requests_timeout": 25,
                    },
                    "watermark": {"enabled": False, "value": "FromBackup"},
                },
            }
            cfg_file.write_text(json.dumps(source_cfg, ensure_ascii=False, indent=2), encoding="utf-8")

            with patch.object(cb.paths, "BOT_SETTINGS_DIR", str(settings_dir)), \
                 patch.object(cb.paths, "STORAGE_DIR", str(storage_dir)), \
                 patch.object(cb.paths, "CACHE_DIR", str(cache_dir)), \
                 patch.object(cb.paths, "CONFIG_FILE", str(cfg_file)):
                exported_payload = cb.create_backup_payload(include_images=False)
                exported_cfg = json.loads(
                    cb._decode_entry(exported_payload["bot_settings"]["config.json"]).decode("utf-8")
                )
                # Токен Telegram-бота никогда не попадает в backup!
                self.assertNotIn("token", exported_cfg["telegram"]["api"])
                self.assertEqual(exported_cfg["telegram"]["api"]["proxy"], "socks5://tg-src:1080")
                self.assertEqual(exported_cfg["telegram"]["bot"]["signed_users"], [222, 333])

                # Проверка инспекции секций
                avail = cb.inspect_backup_transferable_sections(exported_payload)
                self.assertTrue(avail["has_playerok_auth"])
                self.assertEqual(avail["playerok_auth_kind"], "cookies")
                self.assertTrue(avail["has_playerok_proxy"])
                self.assertTrue(avail["has_telegram_settings"])
                self.assertEqual(avail["telegram_users_count"], 2)
                self.assertTrue(avail["has_telegram_proxy"])

                # --- 2. Настраиваем целевой бот (на API-ключе, со своим прокси и TG) ---
                local_cfg = {
                    "activation_code": "ACT-LOCAL",
                    "telegram": {
                        "api": {
                            "token": "LOCAL_BOT_TOKEN",
                            "mode": "direct",
                            "proxy": "socks5://tg-local:1080",
                            "custom_api_url": "",
                            "auto_fallback": True,
                        },
                        "bot": {
                            "password": "local_password",
                            "password_auth_enabled": True,
                            "signed_users": [111],
                        },
                    },
                    "playerok": {
                        "api": {
                            "api_key": "plk_bound_current",
                            "token": "",
                            "cookies": "",
                            "user_id": "u_local",
                            "username": "local_user",
                            "user_agent": "LocalUA",
                            "proxy": "http://pl-local-proxy:8080",
                            "requests_timeout": 10,
                        },
                        "watermark": {"enabled": True, "value": "OldLocal"},
                    },
                }

                # 2a. По умолчанию (все 3 выключены): ни cookies, ни прокси Playerok, ни настройки TG не перезаписываются!
                cfg_file.write_text(json.dumps(local_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                cb.apply_backup_payload(exported_payload)
                res_default = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(res_default["playerok"]["api"]["api_key"], "plk_bound_current")
                self.assertEqual(res_default["playerok"]["api"]["cookies"], "")
                self.assertEqual(res_default["playerok"]["api"]["proxy"], "http://pl-local-proxy:8080")
                self.assertEqual(res_default["telegram"]["api"]["token"], "LOCAL_BOT_TOKEN")
                self.assertEqual(res_default["telegram"]["api"]["proxy"], "socks5://tg-local:1080")
                self.assertEqual(res_default["telegram"]["bot"]["signed_users"], [111])
                self.assertEqual(res_default["activation_code"], "ACT-LOCAL")
                # Рабочие настройки из backup применились
                self.assertEqual(res_default["playerok"]["api"]["requests_timeout"], 25)
                self.assertEqual(res_default["playerok"]["watermark"], {"enabled": False, "value": "FromBackup"})

                # 2b. Включаем ТОЛЬКО прокси Playerok
                cfg_file.write_text(json.dumps(local_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                cb.apply_backup_payload(
                    exported_payload,
                    cb.BackupRestoreOptions(transfer_playerok_proxy=True),
                )
                res_proxy = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(res_proxy["playerok"]["api"]["api_key"], "plk_bound_current")
                self.assertEqual(res_proxy["playerok"]["api"]["cookies"], "")
                self.assertEqual(res_proxy["playerok"]["api"]["proxy"], "http://pl-src-proxy:8080")
                self.assertEqual(res_proxy["telegram"]["bot"]["signed_users"], [111])

                # 2c. Включаем ТОЛЬКО настройки Telegram (переносятся юзеры и прокси TG, токен бота сохранён, оператор 111 не потерян!)
                # Даже если в чужом/ручном backup вдруг окажется поле telegram.api.token — оно игнорируется!
                crafted_payload = json.loads(json.dumps(exported_payload))
                crafted_cfg = json.loads(crafted_payload["bot_settings"]["config.json"]["content"])
                crafted_cfg["telegram"]["api"]["token"] = "EVIL_BACKUP_TOKEN"
                crafted_payload["bot_settings"]["config.json"]["content"] = json.dumps(crafted_cfg)

                cfg_file.write_text(json.dumps(local_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                cb.apply_backup_payload(
                    crafted_payload,
                    cb.BackupRestoreOptions(transfer_telegram_settings=True),
                    actor_user_id=111,
                )
                res_tg = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(res_tg["telegram"]["api"]["token"], "LOCAL_BOT_TOKEN")
                self.assertEqual(res_tg["telegram"]["api"]["proxy"], "socks5://tg-src:1080")
                self.assertEqual(res_tg["telegram"]["api"]["mode"], "proxy")
                self.assertFalse(res_tg["telegram"]["api"]["auto_fallback"])
                self.assertEqual(res_tg["telegram"]["bot"]["signed_users"], [222, 333, 111])
                self.assertFalse(res_tg["telegram"]["bot"]["password_auth_enabled"])
                # Playerok auth и прокси остались локальными
                self.assertEqual(res_tg["playerok"]["api"]["api_key"], "plk_bound_current")
                self.assertEqual(res_tg["playerok"]["api"]["proxy"], "http://pl-local-proxy:8080")

                # 2d. Включаем ТОЛЬКО куки / API-ключ Playerok
                cfg_file.write_text(json.dumps(local_cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                cb.apply_backup_payload(
                    exported_payload,
                    cb.BackupRestoreOptions(transfer_playerok_auth=True),
                )
                res_auth = json.loads(cfg_file.read_text(encoding="utf-8"))
                self.assertEqual(res_auth["playerok"]["api"]["api_key"], "")
                self.assertEqual(res_auth["playerok"]["api"]["cookies"], "token=src_cookies")
                self.assertEqual(res_auth["playerok"]["api"]["token"], "src_cookie_token")
                # Прокси Playerok и Telegram остались локальными
                self.assertEqual(res_auth["playerok"]["api"]["proxy"], "http://pl-local-proxy:8080")
                self.assertEqual(res_auth["telegram"]["bot"]["signed_users"], [111])

                # 2e. Бэкап без config.json не должен удалять bot_settings/config.json
                no_cfg_payload = {
                    "schema": cb.BACKUP_SCHEMA,
                    "version": cb.BACKUP_VERSION,
                    "created_at": "2026-12-01T00:00:00+00:00",
                    "bot_settings": {},
                    "plugins_storage": {},
                    "meta": {"bot_settings_files": 0, "plugin_folders": 0, "plugin_files": 0},
                }
                cb.apply_backup_payload(no_cfg_payload)
                self.assertTrue(cfg_file.exists())

                # --- 3. Проверяем интерактивное переключение кнопок в Telegram callback ---
                pending_zip = cb.save_backup_payload_to_zip(exported_payload, "pending_toggle_test")
                try:
                    st_box = {
                        "data": {
                            "config_backup_pending_path": pending_zip,
                            "config_backup_pending_summary": "summary",
                            "config_backup_restore_options": cb.BackupRestoreOptions().to_dict(),
                            "config_backup_available_sections": avail,
                        }
                    }
                    fake_state = MagicMock()

                    async def _get_data():
                        return dict(st_box["data"])

                    async def _upd_data(**kw):
                        st_box["data"].update(kw)

                    fake_state.get_data = _get_data
                    fake_state.update_data = _upd_data

                    rendered = []

                    async def _throw(**kw):
                        rendered.append(kw)

                    alerts = []

                    async def _ans(text="", show_alert=False):
                        alerts.append((text, show_alert))

                    fake_cb = MagicMock()
                    fake_cb.from_user = pytypes.SimpleNamespace(id=111)
                    fake_cb.data = cb_templ.CONFIG_BACKUP_TOGGLE_TG_SETTINGS_CB
                    fake_cb.answer = _ans

                    with patch.object(cb_handler.sett, "get", return_value=local_cfg), \
                         patch.object(cb_handler, "throw_float_message", side_effect=_throw):
                        asyncio.run(cb_handler.callback_config_backup_toggle_option(fake_cb, fake_state))
                        self.assertTrue(st_box["data"]["config_backup_restore_options"]["transfer_telegram_settings"])
                        self.assertFalse(st_box["data"]["config_backup_restore_options"]["transfer_playerok_auth"])
                        self.assertIn("✅ перенести из backup", rendered[-1]["text"])

                        # Если секции нет в backup -> кнопка не включается и показывается alert
                        st_box["data"]["config_backup_available_sections"] = {
                            **avail,
                            "has_playerok_proxy": False,
                        }
                        fake_cb.data = cb_templ.CONFIG_BACKUP_TOGGLE_PL_PROXY_CB
                        asyncio.run(cb_handler.callback_config_backup_toggle_option(fake_cb, fake_state))
                        self.assertFalse(st_box["data"]["config_backup_restore_options"]["transfer_playerok_proxy"])
                        self.assertTrue(alerts and alerts[-1][1])
                finally:
                    if os.path.exists(pending_zip):
                        os.remove(pending_zip)


class TestUpdaterBotImagesAndStartBannerAutoHeal(unittest.TestCase):
    def test_updater_updates_bot_images_while_preserving_user_dirs_and_custom_images(self):
        import io
        import zipfile
        from pathlib import Path
        import updater

        self.assertNotIn("bot_images", updater.KEEP)
        self.assertIn("storage", updater.KEEP)
        self.assertIn("bot_settings", updater.KEEP)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "bot_images" / "start_images").mkdir(parents=True)
            (root / "bot_settings").mkdir(parents=True)
            (root / "storage" / "plugins" / "gift").mkdir(parents=True)

            # Пользовательские данные и кастомная картинка не должны пострадать
            (root / "bot_settings" / "config.json").write_text('{"keep": true}', encoding="utf-8")
            (root / "storage" / "plugins" / "gift" / "db.json").write_text('{"ok": 1}', encoding="utf-8")
            (root / "bot_images" / "start_images" / "custom_user_banner.png").write_bytes(b"\x89PNG\r\n\x1a\ncustom")

            fake_png = b"\x89PNG\r\n\x1a\nnewyear2027"
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("Seal-1.3.5/bot.py", "# bot\n")
                zf.writestr("Seal-1.3.5/__init__.py", 'VERSION = "1.3.5"\n')
                zf.writestr("Seal-1.3.5/bot_images/start_images/нг_2027.png", fake_png)
                zf.writestr("Seal-1.3.5/bot_settings/config.json", '{"overwrite": true}')
                zf.writestr("Seal-1.3.5/storage/plugins/gift/db.json", '{"overwrite": true}')

            ok = updater.install_update({"tag_name": "1.3.5"}, buf.getvalue(), root_dir=str(root))
            self.assertTrue(ok)
            self.assertEqual((root / "bot_images" / "start_images" / "нг_2027.png").read_bytes(), fake_png)
            self.assertTrue((root / "bot_images" / "start_images" / "custom_user_banner.png").exists())
            self.assertEqual((root / "bot_settings" / "config.json").read_text(encoding="utf-8"), '{"keep": true}')
            self.assertEqual((root / "storage" / "plugins" / "gift" / "db.json").read_text(encoding="utf-8"), '{"ok": 1}')

    def test_start_banner_auto_download_and_offline_fallback(self):
        import asyncio
        from pathlib import Path
        from tgbot.handlers import commands as cmd_mod

        valid_png = b"\x89PNG\r\n\x1a\n" + b"0" * 64

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            start_dir = root / "bot_images" / "start_images"
            start_dir.mkdir(parents=True)
            fallback_banner = start_dir / "хелуин тюлень.png"
            fallback_banner.write_bytes(valid_png)
            target_banner = start_dir / "нг_2027.png"

            cmd_mod._START_BANNER_DOWNLOAD_FAILED_AT.clear()
            requested_urls: list[str] = []

            def _fake_get_ok(url, timeout=None):
                requested_urls.append(url)
                # Первая ссылка (по тегу) возвращает 404, вторая (main) отдаёт валидный PNG
                if "/main/" not in url:
                    return pytypes.SimpleNamespace(status_code=404, content=b"<html>404</html>")
                return pytypes.SimpleNamespace(status_code=200, content=valid_png)

            with patch.object(cmd_mod.paths, "ROOT_DIR", str(root)), \
                 patch.object(cmd_mod.paths, "START_IMAGES_DIR", str(start_dir)), \
                 patch.object(cmd_mod.paths, "START_BANNER_IMAGE_FILE", str(target_banner)), \
                 patch.object(cmd_mod.requests, "get", side_effect=_fake_get_ok):
                resolved = asyncio.run(cmd_mod._ensure_start_banner_image_path())
                self.assertEqual(resolved, str(target_banner))
                self.assertTrue(target_banner.is_file())
                self.assertEqual(target_banner.read_bytes(), valid_png)
                # Кириллица должна быть URL-encoded
                self.assertTrue(any("%D0%BD%D0%B3_2027.png" in u for u in requested_urls))

                # Повторный вызов не ходит в сеть, файл уже локально
                prev_calls = len(requested_urls)
                resolved_again = asyncio.run(cmd_mod._ensure_start_banner_image_path())
                self.assertEqual(resolved_again, str(target_banner))
                self.assertEqual(len(requested_urls), prev_calls)

            # Случай 2: сеть недоступна / сервер отдаёт HTML -> не сохраняем битый файл и откатываемся на существующий баннер
            target_banner.unlink()
            cmd_mod._START_BANNER_DOWNLOAD_FAILED_AT.clear()
            fail_calls = []

            def _fake_get_bad(url, timeout=None):
                fail_calls.append(url)
                return pytypes.SimpleNamespace(status_code=200, content=b"<html>not an image</html>")

            with patch.object(cmd_mod.paths, "ROOT_DIR", str(root)), \
                 patch.object(cmd_mod.paths, "START_IMAGES_DIR", str(start_dir)), \
                 patch.object(cmd_mod.paths, "START_BANNER_IMAGE_FILE", str(target_banner)), \
                 patch.object(cmd_mod.requests, "get", side_effect=_fake_get_bad):
                resolved_fb = asyncio.run(cmd_mod._ensure_start_banner_image_path())
                self.assertFalse(target_banner.exists())
                self.assertEqual(resolved_fb, str(fallback_banner))
                # Повторный вызов в пределах cooldown не долбит GitHub снова
                calls_after_first = len(fail_calls)
                resolved_fb2 = asyncio.run(cmd_mod._ensure_start_banner_image_path())
                self.assertEqual(resolved_fb2, str(fallback_banner))
                self.assertEqual(len(fail_calls), calls_after_first)


if __name__ == "__main__":
    unittest.main()
