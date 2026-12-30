from __future__ import annotations

import time

import asyncio

from collections import deque
from datetime import date, datetime
from html import escape
import json
import os
import queue
from urllib.parse import quote

from threading import Lock, Thread
import textwrap
import shutil
from typing import Any, Awaitable
from colorama import Fore
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

import paths
from core.cute_utilities import get_random_cute_png_path
from core.chat_images import existing_image_paths, missing_refs
from core import raise_packs
from core.text import esc, mask_api_key, safe_error
from playerokapi.account import Account
from playerokapi import exceptions as plapi_exceptions
from playerokapi.enums import *
from playerokapi.listener.events import *
from playerokapi.listener.listener import EventListener
from playerokapi.types import Chat, Item

from __init__ import ACCENT_COLOR, VERSION, DEVELOPER, REPOSITORY, SECONDARY_COLOR, HIGHLIGHT_COLOR, SUCCESS_COLOR
from core.auto_deliveries import (
    AUTO_DELIVERY_KIND_MULTI, AUTO_DELIVERY_KIND_STATIC, match_auto_delivery_keyphrase,
    normalize_auto_deliveries, render_multi_delivery, render_static_delivery,
)
from core.utils import set_title, shutdown, run_async_in_thread
from core.handlers import add_bot_event_handler, add_playerok_event_handler, call_bot_event, call_playerok_event
from core.error_stats import get_playerok_connection_health, mark_playerok_startup_fatal_incident
from settings import DATA, Settings as sett
from logging import getLogger
from data import Data as data
from tgbot.telegrambot import get_telegram_bot, get_telegram_bot_loop
from tgbot.templates import log_text, log_new_mess_kb, log_new_deal_kb, log_delivery_failed_kb
from tgbot.utils.message_formatter import format_system_message

from .placeholders import format_template
from .delivery_history import (
    STATUS_FAILED as DELIVERY_STATUS_FAILED, STATUS_OUT_OF_STOCK as DELIVERY_STATUS_OUT_OF_STOCK,
    STATUS_SENT as DELIVERY_STATUS_SENT, add_record as add_delivery_record,
    get_record as get_delivery_record, update_record as update_delivery_record,
)
from . import product_stats
from .stats import (
    get_stats, load_stats, record_new_deal, record_raise, record_refund,
    record_review, set_stats,
)
from .raise_times import (
    cleanup_completed_timings,
    get_last_raise_time,
    get_msk_now,
    get_raise_times,
    is_pack_timing_completed,
    is_timing_completed,
    load_raise_times,
    mark_pack_timing_completed,
    mark_timing_completed,
    set_last_raise_time,
    set_raise_times,
    should_raise_item,
)
from .auto_reminder import (
    add_deal_to_monitor as add_deal_to_auto_reminder,
    remove_deal_from_monitor as remove_deal_from_auto_reminder,
    check_auto_reminders_task,
)


SENT_LOOKBACK = 300  # запас на расхождение часов при сверке чата перед ретраем
from core.api_key_migration import (
    API_KEY_REMINDER_CHECK_SECONDS,
    COOKIE_DEPRECATION_DATE,
    build_reminder_content as build_api_key_reminder_content,
    mark_reminder_sent as mark_api_key_reminder_sent,
    should_send_reminder as should_send_api_key_reminder,
)


def _maybe_delivered(err: Exception) -> bool:
    """True, если запрос отправки мог дойти до Playerok, несмотря на исключение."""
    if isinstance(err, plapi_exceptions.RequestError):
        # Playerok вернул GraphQL-ошибку — сообщение точно не создано
        return False
    if isinstance(err, (plapi_exceptions.UnauthorizedError, plapi_exceptions.CloudflareDetectedException)):
        return False
    if isinstance(err, plapi_exceptions.RequestOutcomeUnknownError):
        return True
    if isinstance(err, plapi_exceptions.CurlTimeoutError):
        return True
    if isinstance(err, plapi_exceptions.RequestFailedError):
        status = getattr(err, "status_code", None)
        return status != 429
    return True


def _norm_text(text: str | None) -> str:
    return "\n".join(line.rstrip() for line in (text or "").replace("\r\n", "\n").strip().split("\n"))


def _iso_timestamp(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def get_playerok_bot() -> PlayerokBot | None:
    if hasattr(PlayerokBot, "instance"):
        return getattr(PlayerokBot, "instance")


class PlayerokBot:
    def __new__(cls, *args, **kwargs) -> PlayerokBot:
        if not hasattr(cls, "instance"):
            cls.instance = super(PlayerokBot, cls).__new__(cls)
        return getattr(cls, "instance")

    def __init__(self):
        self.logger = getLogger("seal.playerok")

        self.config = sett.get("config")
        self.messages = sett.get("messages")
        self.custom_commands = sett.get("custom_commands")
        self.auto_deliveries = normalize_auto_deliveries(sett.get("auto_deliveries") or [])
        self.auto_restore_items = sett.get("auto_restore_items")
        self.auto_raise_items = sett.get("auto_raise_items")
        self.auto_complete_items = sett.get("auto_complete_items")

        load_stats()
        self.stats = get_stats()

        load_raise_times()
        self.raise_times = get_raise_times()

        self.is_connected = False
        self.connection_error = None
        self.account = None
        self.playerok_account = None
        self._listener_task = None
        self._auto_raise_items_task = None
        self._auto_reminder_task = None
        self._background_loops_started = False
        self._event_handlers_registered = False
        self._last_antibot_prompt_ts = 0.0
        self._antibot_prompt_cooldown_seconds = 600
        self._cookies_save_lock = Lock()
        self._cookies_base: str | None = None
        self._sent_ids: dict[str, deque] = {}
        self._sent_ids_lock = Lock()
        self._after_sale_queue: queue.Queue = queue.Queue()
        self._after_sale_pending: set[str] = set()
        self._after_sale_lock = Lock()
        self._after_sale_worker_started = False
        self._last_api_key_reminder_check = 0.0
        self._startup_api_key_reminder_sent = False

        if self._is_playerok_api_ready():
            self._try_connect()
        else:
            self.connection_error = (
                "Ожидаю активацию Playerok: задайте API-ключ (или cookies и User-Agent) через Telegram."
            )

        self.__saved_chats: dict[str, Chat] = {}

    @staticmethod
    def _extract_cookie_value(cookie_header: str | None, name: str) -> str:
        raw = str(cookie_header or "").strip()
        if not raw:
            return ""
        if raw.lower().startswith("cookie:"):
            raw = raw.split(":", 1)[1].strip()
        target = name.strip().lower()
        for part in raw.split(";"):
            chunk = part.strip()
            if not chunk or "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            if key.strip().lower() == target:
                return value.strip()
        return ""

    @classmethod
    def _extract_token_from_cookie_header(cls, cookie_header: str | None) -> str:
        return cls._extract_cookie_value(cookie_header, "token")

    @classmethod
    def _extract_refresh_from_cookie_header(cls, cookie_header: str | None) -> str:
        return cls._extract_cookie_value(cookie_header, "refresh")

    def _is_playerok_api_ready(self) -> bool:
        api_cfg = self.config.get("playerok", {}).get("api", {})
        api_key = str(api_cfg.get("api_key") or "").strip()
        if api_key:
            return True
        cookies = str(api_cfg.get("cookies") or "").strip()
        user_agent = str(api_cfg.get("user_agent") or "").strip()
        token = str(api_cfg.get("token") or "").strip()
        cookie_token = self._extract_token_from_cookie_header(cookies)
        cookie_refresh = self._extract_refresh_from_cookie_header(cookies)
        return bool(cookies and user_agent and (token or cookie_token or cookie_refresh))

    def _start_daemon_thread(self, target, args: tuple = (), name: str | None = None):
        thread = Thread(target=target, args=args, daemon=True, name=name)
        thread.start()
        return thread

    def _record_new_deal_async(self, deal: types.ItemDeal):
        deal_id = str(getattr(deal, "id", "unknown"))

        def _worker():
            item_name = getattr(getattr(deal, "item", None), "name", None)
            amount, premium_cost = self._deal_financials(deal)
            record_new_deal(amount, item_name=item_name, premium_cost=premium_cost)
            try:
                product_stats.record_sale(
                    getattr(deal, "id", None), item_name, amount,
                    buyer=getattr(getattr(deal, "user", None), "username", None),
                    premium_cost=premium_cost,
                )
            except Exception as e:
                self.logger.error(f"Не удалось записать продажу в статистику по товарам: {e}")

        self._start_daemon_thread(_worker, name=f"record-new-deal-{deal_id}")

    def _record_refund_async(self, deal: types.ItemDeal):
        deal_id = str(getattr(deal, "id", "unknown"))

        def _worker():
            amount = self._deal_amount(deal)
            record_refund(amount)
            try:
                product_stats.record_refund(
                    getattr(deal, "id", None), getattr(getattr(deal, "item", None), "name", None), amount,
                )
            except Exception as e:
                self.logger.error(f"Не удалось записать возврат в статистику по товарам: {e}")

        self._start_daemon_thread(_worker, name=f"record-refund-{deal_id}")

    def _record_review_async(self, deal: types.ItemDeal | None = None):
        def _worker():
            record_review()
            if deal is None:
                return
            try:
                product_stats.record_review(
                    getattr(deal, "id", None),
                    getattr(getattr(deal, "item", None), "name", None),
                    getattr(getattr(deal, "review", None), "rating", None),
                )
            except Exception as e:
                self.logger.error(f"Не удалось записать оценку в статистику по товарам: {e}")

        self._start_daemon_thread(_worker, name="record-review")

    def _record_raise_async(self, amount: float, item_name: str | None = None):
        def _worker():
            record_raise(amount)
            if not item_name:
                return
            try:
                product_stats.record_raise(item_name, amount)
            except Exception as e:
                self.logger.error(f"Не удалось записать поднятие в статистику по товарам: {e}")

        self._start_daemon_thread(_worker, name="record-raise")

    def start_product_history_import(self) -> bool:
        """Загрузка последних продаж в статистику по товарам (если ещё не загружены)."""
        try:
            return product_stats.start_history_import(lambda: self.account if self.is_connected else None,
                                                      log=self.logger)
        except Exception as e:
            self.logger.error(f"Не удалось запустить загрузку истории продаж: {e}")
            return False

    def _should_auto_complete_deal(self, deal: types.ItemDeal) -> bool:
        auto_complete_config = self.config["playerok"].get("auto_complete_deals", {})
        if not auto_complete_config.get("enabled"):
            return False

        auto_complete_items = self.auto_complete_items or {}
        should_complete_deal = bool(auto_complete_config.get("all", True))
        item_name_lower = str(getattr(getattr(deal, "item", None), "name", "") or "").lower()

        is_excluded = False
        for excluded_keyphrases in auto_complete_items.get("excluded", []):
            if not isinstance(excluded_keyphrases, list):
                continue
            if any(
                str(phrase).strip().lower() in item_name_lower
                or item_name_lower == str(phrase).strip().lower()
                for phrase in excluded_keyphrases
                if str(phrase).strip()
            ):
                is_excluded = True
                break

        if is_excluded:
            return False

        if should_complete_deal:
            return True

        for included_keyphrases in auto_complete_items.get("included", []):
            if not isinstance(included_keyphrases, list):
                continue
            if any(
                str(phrase).strip().lower() in item_name_lower
                or item_name_lower == str(phrase).strip().lower()
                for phrase in included_keyphrases
                if str(phrase).strip()
            ):
                return True

        return False

    def _auto_complete_deal_worker(self, deal: types.ItemDeal):
        if not self.is_connected or self.account is None:
            return

        success = False
        attempts = 3
        delay = 3
        deal_id = getattr(deal, "id", None)

        for attempt in range(attempts):
            try:
                self.account.update_deal(deal_id, ItemDealStatuses.SENT)
                success = True
                break
            except Exception as e:
                self.logger.warning(
                    f'Неудачная попытка ({attempt + 1}/{attempts}) подтвердить сделку {deal_id}:\n{e}'
                )
                time.sleep(delay)

        if success:
            self.logger.info(f'Автоматически подтвердил сделку {deal_id}')
        else:
            self.logger.error(f'Автоматически подтверждение не сработало {deal_id}\nПричина: сайт хуйни')

    def _deal_financials(self, deal: types.ItemDeal) -> tuple[float, float]:
        """
        Возвращает кортеж ``(чистая_выручка, расход_на_премиум)`` по сделке:
        - чистая выручка (после комиссии Playerok): transaction.value -> fee_multiplier -> оценка;
        - расход на Премиум-статус: item.priorityPrice (0.0 если товар без Премиума).
        """
        from .deal_revenue import (
            extract_deal_premium_cost,
            record_observed_ratio,
            resolve_deal_revenue,
        )

        full_deal = deal
        deal_id = getattr(deal, "id", None)
        gross_price = getattr(getattr(deal, "item", None), "price", None)

        item_obj = getattr(full_deal, "item", None)
        prio = getattr(item_obj, "priority", None)
        prio_is_default = (getattr(prio, "name", str(prio) if prio is not None else "").upper() == "DEFAULT")
        has_tx_val = getattr(getattr(full_deal, "transaction", None), "value", None) is not None
        has_prio_info = (getattr(item_obj, "priority_price", None) is not None) or prio_is_default

        if has_tx_val and has_prio_info:
            net = round(float(full_deal.transaction.value), 2)
            record_observed_ratio(gross_price, net)
            return net, extract_deal_premium_cost(full_deal)

        # Получаем полную сделку, чтобы иметь и transaction.value, и item.priorityPrice
        for attempt in range(1, 6):
            try:
                if self.is_connected and self.account is not None and deal_id:
                    fetched_deal = self.account.get_deal(deal_id)
                    if fetched_deal is not None:
                        full_deal = fetched_deal

                if getattr(full_deal, "transaction", None):
                    val = getattr(full_deal.transaction, "value", None)
                    if val is not None:
                        net = round(float(val), 2)
                        record_observed_ratio(
                            getattr(getattr(full_deal, "item", None), "price", None) or gross_price,
                            net,
                        )
                        return net, extract_deal_premium_cost(full_deal)
            except Exception as e:
                self.logger.warning(
                    f"Не удалось получить transaction.value для сделки {deal_id} "
                    f"(попытка {attempt}/5): {e}"
                )

            if attempt < 5:
                time.sleep(4)

        amount, source = resolve_deal_revenue(full_deal)
        if source in ("fee_multiplier", "estimated"):
            self.logger.info(
                f"Сделка {deal_id}: transaction.value недоступен — выручка после комиссии оценена ({source}): {amount}₽"
            )
        return amount, extract_deal_premium_cost(full_deal)

    def _deal_amount(self, deal: types.ItemDeal) -> float:
        """Возвращает чистую выручку продавца по сделке (после вычета комиссии Playerok)."""
        return self._deal_financials(deal)[0]

    def _format_deal_line(self, deal_id: str | None, emoji: str = "🧾") -> str:
        safe_deal_id = escape(str(deal_id or "—"))
        return f"<b>{emoji} Сделка:</b> <code>{safe_deal_id}</code>"

    def _format_buyer_line(self, username: str | None, emoji: str = "👤") -> str:
        safe_username_raw = str(username or "Неизвестно")
        safe_username = escape(safe_username_raw)
        username_slug = str(username or "").strip()

        if not username_slug:
            return f"<b>{emoji} Покупатель:</b> {safe_username}"

        profile_link = f"https://playerok.com/profile/{quote(username_slug, safe='')}"
        return f'<b>{emoji} Покупатель:</b> <a href="{profile_link}">{safe_username}</a>'

    def _schedule_telegram_coroutine(self, coro: Awaitable[Any]) -> None:
        tg_loop = get_telegram_bot_loop()
        if tg_loop is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(coro, tg_loop)
        except Exception as e:
            self.logger.debug(f"Не удалось поставить Telegram-корутины в очередь: {e}")

    def _notify_startup_status(self, active: bool, details: str) -> None:
        tg_bot = get_telegram_bot()
        if tg_bot is None:
            return
        try:
            tg_bot._playerok_startup_active = bool(active)
            tg_bot._playerok_startup_details = str(details or "").strip()
        except Exception:
            pass

        self._schedule_telegram_coroutine(
            tg_bot.update_playerok_startup_status(active=active, details=details)
        )

    @staticmethod
    def _detect_antibot_connect_error(error: Exception) -> tuple[bool, str]:
        if isinstance(error, plapi_exceptions.CloudflareDetectedException):
            vendor_title = str(getattr(error, "vendor_title", "") or "").strip() or "Cloudflare"
            return True, vendor_title

        lower_text = str(error).lower()
        if "ddos-guard" in lower_text:
            return True, "DDoS-Guard"
        if "cloudflare" in lower_text:
            return True, "Cloudflare"
        return False, ""

    def _on_playerok_cookies_update(self, cookies: dict[str, str]) -> None:
        # Playerok продлил сессию и выдал новые токены — сохраняем в config атомарно без лишнего reconnect
        try:
            account_obj = self.account
            if account_obj is not None and hasattr(account_obj, "_serialize_cookie_map"):
                str_cookies = account_obj._serialize_cookie_map(cookies)
            else:
                str_cookies = "; ".join(f"{k}={v}" for k, v in cookies.items() if str(k).strip())
            if not str_cookies:
                return

            token_value = str(cookies.get("token") or "").strip()

            with self._cookies_save_lock:
                def _apply(config: dict) -> bool:
                    api_cfg = config.setdefault("playerok", {}).setdefault("api", {})
                    current = str(api_cfg.get("cookies") or "")
                    if current != str_cookies and self._cookies_base is not None and current != self._cookies_base:
                        # пока бот работал, куки поменяли вручную в Telegram — старые поверх не пишем
                        return False
                    self._cookies_base = str_cookies
                    changed = False
                    if current != str_cookies:
                        api_cfg["cookies"] = str_cookies
                        changed = True
                    if token_value and str(api_cfg.get("token") or "") != token_value:
                        api_cfg["token"] = token_value
                        changed = True
                    return changed

                changed = sett.edit("config", _apply)
                if changed and isinstance(self.config, dict):
                    local_api = self.config.setdefault("playerok", {}).setdefault("api", {})
                    local_api["cookies"] = str_cookies
                    if token_value:
                        local_api["token"] = token_value
        except Exception as e:
            self.logger.debug(f"Не удалось сохранить обновлённые cookies Playerok: {e}")

    def _on_playerok_session_ended(self) -> None:
        api_key_active = bool(str((self.config or {}).get("playerok", {}).get("api", {}).get("api_key") or "").strip())
        if api_key_active:
            self.logger.warning(
                f"{Fore.LIGHTRED_EX}⚠️ API-ключ Playerok не принят (истёк или отозван). "
                f"Выпустите новый ключ на playerok.com/api-keys."
            )
            self._prompt_cookie_recovery(vendor_title="", reason="api_key_invalid")
            return
        self.logger.warning(
            f"{Fore.LIGHTRED_EX}⚠️ Сессия Playerok завершилась (Playerok отказал в продлении). "
            f"Нужны свежие cookies или API-ключ."
        )
        self._prompt_cookie_recovery(vendor_title="", reason="session_ended")

    def _prompt_cookie_recovery(self, vendor_title: str, reason: str = "antibot") -> None:
        if not self._is_playerok_api_ready():
            return

        tg_bot = get_telegram_bot()
        if tg_bot is None:
            return

        try:
            if tg_bot._is_playerok_onboarding_required(sett.get("config")):
                return
        except Exception:
            pass

        try:
            if tg_bot.is_playerok_recovery_dialog_active():
                return
        except Exception:
            pass

        signed_users = (
            sett.get("config")
            .get("telegram", {})
            .get("bot", {})
            .get("signed_users", [])
        )
        if not isinstance(signed_users, list) or not signed_users:
            return

        now_ts = time.time()
        if now_ts - self._last_antibot_prompt_ts < float(self._antibot_prompt_cooldown_seconds):
            return
        self._last_antibot_prompt_ts = now_ts

        if reason == "api_key_invalid":
            recovery_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔑 Ввести новый API-ключ", callback_data="playerok_auth_enter_api_key")],
                    [InlineKeyboardButton(text="❌ Отмена", callback_data="playerok_recovery_cancel")],
                ]
            )
            details = "🔑 API-ключ не принят — обнови ключ, и переподключусь."
            title = "⚠️ API-ключ Playerok перестал работать"
            notify_text = (
                "🔑 Playerok отклонил текущий API-ключ (401 Unauthorized — ключ истёк или отозван).\n\n"
                "Выпустите новый ключ на <a href=\"https://playerok.com/api-keys\">playerok.com/api-keys</a> "
                "и нажмите кнопку ниже — бот переподключится автоматически."
            )
        else:
            recovery_kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔑 Перейти на API-ключ (рекомендуется)", callback_data="playerok_auth_enter_api_key")],
                    [InlineKeyboardButton(text="📥 Отправить cookies", callback_data="playerok_recovery_open")],
                    [InlineKeyboardButton(text="❌ Отмена", callback_data="playerok_recovery_cancel")],
                ]
            )
            details = "🍪 Нужны свежие cookies или API-ключ — обнови, и переподключусь."
            if reason == "session_ended":
                title = "⚠️ Сессия Playerok закончилась"
                notify_text = (
                    "🍪 Playerok больше не принимает текущие cookies бота "
                    "(скорее всего, из аккаунта вышли на сайте).\n\n"
                    "Рекомендуем перейти на 🔑 <b>API-ключ</b> (cookies работают до 31.01.2027) "
                    "или отправьте свежие cookies — бот переподключится автоматически."
                )
            else:
                title = "⚠️ Требуется обновление авторизации"
                notify_text = (
                    f"⚠️ Обнаружена защита {esc(vendor_title)} при подключении к Playerok.\n\n"
                    "Рекомендуем перейти на 🔑 <b>API-ключ</b> (он не зависит от cookies и браузерной защиты) "
                    "или обновите cookies через Telegram."
                )

        self._notify_startup_status(active=False, details=details)
        self._schedule_telegram_coroutine(
            tg_bot.log_event(
                text=log_text(title=title, text=notify_text),
                kb=recovery_kb,
            )
        )

    def _maybe_remind_api_key_migration(self) -> None:
        """
        Предлагает заменить cookies на API-ключ Playerok:
        - 1 раз сразу после рестарта бота (как только готов Telegram);
        - далее раз в неделю, пока до 31.01.2027 остаётся больше недели;
        - когда остаётся неделя или меньше (≤ 7 дн.) — раз в день.
        """
        try:
            config = sett.get("config") or {}
            api_cfg = config.get("playerok", {}).get("api", {})
            if str(api_cfg.get("api_key") or "").strip():
                return
            if not self.is_connected:
                return

            is_startup_prompt = not getattr(self, "_startup_api_key_reminder_sent", False)
            now_ts = time.time()
            if not is_startup_prompt and (now_ts - self._last_api_key_reminder_check < API_KEY_REMINDER_CHECK_SECONDS):
                return

            should_send, days_left = should_send_api_key_reminder(force=is_startup_prompt)
            if not should_send:
                self._last_api_key_reminder_check = now_ts
                return

            tg_bot = get_telegram_bot()
            tg_loop = get_telegram_bot_loop()
            if tg_bot is None or tg_loop is None:
                return

            self._startup_api_key_reminder_sent = True
            self._last_api_key_reminder_check = now_ts
            mark_api_key_reminder_sent()

            title, body = build_api_key_reminder_content(days_left)
            kb = InlineKeyboardMarkup(
                inline_keyboard=[
                    [InlineKeyboardButton(text="🔑 Подключить API-ключ", callback_data="enter_api_key")],
                    [InlineKeyboardButton(text="❌ Скрыть", callback_data="destroy")],
                ]
            )

            self._schedule_telegram_coroutine(
                tg_bot.log_event(
                    text=log_text(title=title, text=body),
                    kb=kb,
                )
            )
        except Exception as e:
            self.logger.debug(f"Не удалось проверить напоминание о переходе на API-ключ: {e}")

    def _try_connect(self) -> bool:
        self.config = sett.get("config")
        if not self._is_playerok_api_ready():
            self.connection_error = "Ожидаю активацию Playerok: задайте API-ключ (или cookies и User-Agent) в Telegram."
            self.is_connected = False
            self.account = None
            self.playerok_account = None
            return False

        try:
            api_cfg = self.config["playerok"]["api"]
            api_key_value = str(api_cfg.get("api_key") or "").strip()
            cookies_value = str(api_cfg.get("cookies") or "").strip()
            token_value = str(api_cfg.get("token") or "").strip()
            if not token_value:
                token_value = self._extract_token_from_cookie_header(cookies_value)

            with self._cookies_save_lock:
                self._cookies_base = cookies_value

            self.account = Account(
                api_key=api_key_value,
                token=token_value,
                cookies=cookies_value,
                user_agent=api_cfg["user_agent"],
                requests_timeout=api_cfg["requests_timeout"],
                proxy=api_cfg["proxy"] or None,
                on_cookies_update=self._on_playerok_cookies_update,
                on_session_ended=self._on_playerok_session_ended,
            ).get()
            self.playerok_account = self.account
            self.is_connected = True
            self.connection_error = None
            self._last_antibot_prompt_ts = 0.0

            tg_bot = get_telegram_bot()
            if tg_bot is not None:
                try:
                    tg_bot.set_playerok_recovery_dialog_active(user_id=None, active=False)
                except Exception:
                    pass

            proxy_status = "с прокси" if self.config["playerok"]["api"]["proxy"] else "без прокси"
            auth_mode = f"API-ключ {mask_api_key(api_key_value)}" if api_key_value else "cookies"
            self.logger.info(f"{Fore.GREEN}✅ Подключено к Playerok ({auth_mode}, {proxy_status})")
            active_details = f"👤 @{self.account.username} — погнали работать! 🚀"
            self._notify_startup_status(active=True, details=active_details)
            self.start_product_history_import()
            if not api_key_value:
                self._maybe_remind_api_key_migration()
            return True
        except Exception as e:
            self.logger.error(f"{Fore.LIGHTRED_EX}❌ Не удалось подключиться к Playerok: {safe_error(e)}")
            self.connection_error = safe_error(e)
            self.is_connected = False
            self.account = None
            self.playerok_account = None
            api_key_value = str((self.config or {}).get("playerok", {}).get("api", {}).get("api_key") or "").strip()
            is_antibot_error, vendor_title = self._detect_antibot_connect_error(e)
            if is_antibot_error:
                self._prompt_cookie_recovery(vendor_title, reason="antibot")
            elif isinstance(e, plapi_exceptions.UnauthorizedError):
                self._prompt_cookie_recovery("", reason="api_key_invalid" if api_key_value else "session_ended")
            return False

    def get_chat_by_id(self, chat_id: str) -> Chat:
        if not self.is_connected or self.account is None:
            return None
        if chat_id in self.__saved_chats:
            return self.__saved_chats[chat_id]
        self.__saved_chats[chat_id] = self.account.get_chat(chat_id)
        return self.__saved_chats[chat_id]

    def get_chat_by_username(self, username: str) -> Chat:
        if not self.is_connected or self.account is None:
            return None
        if username in self.__saved_chats:
            return self.__saved_chats[username]
        self.__saved_chats[username] = self.account.get_chat_by_username(username)
        return self.__saved_chats[username]

    def reconnect(self) -> tuple[bool, str]:
        self.logger.info(f"{Fore.CYAN}🔄 Попытка переподключения к Playerok...")

        self.config = sett.get("config")

        success = self._try_connect()

        if success:
            self._start_listener()
            return True, f"✅ Успешно переподключено к аккаунту {self.account.username}"
        else:
            return False, f"❌ Не удалось переподключиться: {self.connection_error}"

    def _start_listener(self):
        if self._background_loops_started:
            return
        async def listener_loop():
            listener = None
            while True:
                try:
                    if not self.is_connected or self.account is None:
                        restored = self._try_connect()
                        if not restored or self.account is None:
                            await asyncio.sleep(5)
                            continue
                        self.logger.info("✅ Слушатель восстановил подключение к Playerok и продолжает работу")
                        listener = None

                    current_account = self.account
                    if current_account is None:
                        await asyncio.sleep(3)
                        continue

                    if listener is None or listener.account is not current_account:
                        listener = EventListener(current_account)

                    for event in listener.listen(
                        requests_delay=self.config["playerok"]["api"]["listener_requests_delay"]
                    ):
                        await call_playerok_event(event.type, [self, event])
                except Exception as e:
                    self.logger.warning(f"Слушатель событий перезапускается после ошибки: {e}")
                    await asyncio.sleep(3)
                    listener = None

        async def auto_raise_items_loop():
            """Цикл автоподнятия товаров."""

            def _normalize_mode(raw_mode: str | None) -> str:
                mode_value = str(raw_mode or "interval").strip().lower()
                if mode_value not in {"interval", "timing"}:
                    return "interval"
                return mode_value

            def _parse_timing_slots(raw_timings: list[str] | None) -> list[tuple[str, int]]:
                if not isinstance(raw_timings, list):
                    return []
                unique_slots: dict[str, int] = {}
                for raw_timing in raw_timings or []:
                    timing = str(raw_timing or "").strip()
                    parts = timing.split(":")
                    if len(parts) != 2:
                        continue
                    if not parts[0].isdigit() or not parts[1].isdigit():
                        continue
                    hour = int(parts[0])
                    minute = int(parts[1])
                    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
                        continue
                    normalized = f"{hour:02d}:{minute:02d}"
                    unique_slots[normalized] = hour * 60 + minute
                return sorted(unique_slots.items(), key=lambda item: item[1])

            while True:
                try:
                    auto_raise_config = self.config["playerok"]["auto_raise_items"]

                    # Проверяем включено ли автоподнятие
                    if not auto_raise_config["enabled"]:
                        await asyncio.sleep(60)
                        continue

                    # Тип настройки «Паки»: у каждого пака свои лоты и своё расписание
                    if raise_packs.normalize_source(auto_raise_config.get("source")) == raise_packs.SOURCE_PACKS:
                        started = time.monotonic()
                        await self._auto_raise_packs_tick()
                        # Раз в минуту от начала круга: в режиме «По позиции» места лотов проверяются ежеминутно
                        await asyncio.sleep(max(1.0, 60 - (time.monotonic() - started)))
                        continue

                    # Получаем настройки
                    mode = _normalize_mode(auto_raise_config.get("mode"))
                    interval_hours = auto_raise_config.get("interval_hours", 24.0)
                    raise_all = auto_raise_config.get("all", True)
                    current_msk_date = None
                    active_timing_slot = None

                    if mode == "timing":
                        timing_slots = _parse_timing_slots(auto_raise_config.get("timings", []))
                        if not timing_slots:
                            await asyncio.sleep(60)
                            continue

                        now_msk = get_msk_now()
                        current_msk_date = now_msk.strftime("%Y-%m-%d")
                        cleanup_completed_timings(current_msk_date)

                        now_minutes = now_msk.hour * 60 + now_msk.minute
                        active_timing_slot, active_timing_minutes = min(
                            timing_slots,
                            key=lambda slot: abs(now_minutes - slot[1]),
                        )

                        # Проверяем окно +-5 минут относительно ближайшего тайминга.
                        if abs(now_minutes - active_timing_minutes) > 5:
                            await asyncio.sleep(60)
                            continue

                        # Если этот слот уже выполнен сегодня (по МСК), пропускаем.
                        if is_timing_completed(current_msk_date, active_timing_slot):
                            await asyncio.sleep(60)
                            continue

                    # Получаем все активные товары с премиум статусом
                    my_items = self.get_my_items(statuses=[ItemStatuses.APPROVED])
                    for item in my_items:
                        try:
                            # Проверяем что товар имеет премиум статус (priority != None)
                            if not item.priority or item.priority == PriorityTypes.DEFAULT:
                                continue

                            # Проверяем включения/исключения
                            item_name_lower = item.name.lower()

                            # Проверяем исключения
                            is_excluded = False
                            for excluded_keyphrases in self.auto_raise_items.get("excluded", []):
                                if any(
                                        phrase.lower() in item_name_lower
                                        or item_name_lower == phrase.lower()
                                        for phrase in excluded_keyphrases
                                ):
                                    is_excluded = True
                                    break

                            if is_excluded:
                                continue

                            # Проверяем включения (если не режим "все")
                            if not raise_all:
                                is_included = False
                                for included_keyphrases in self.auto_raise_items.get("included", []):
                                    if any(
                                            phrase.lower() in item_name_lower
                                            or item_name_lower == phrase.lower()
                                            for phrase in included_keyphrases
                                    ):
                                        is_included = True
                                        break

                                if not is_included:
                                    continue

                            should_raise = mode == "timing" or should_raise_item(item.id, interval_hours)

                            # Проверяем нужно ли поднимать.
                            if should_raise:
                                self.logger.info(f"{Fore.CYAN}🔄 Поднимаю товар «{item.name}»...")
                                self.raise_item(item)

                                # Небольшая задержка между поднятиями
                                await asyncio.sleep(2)

                        except Exception as e:
                            self.logger.error(f"{Fore.LIGHTRED_EX}Ошибка при обработке товара «{item.name}»: {Fore.WHITE}{e}", exc_info=True)

                    if mode == "timing" and active_timing_slot and current_msk_date:
                        mark_timing_completed(current_msk_date, active_timing_slot)

                    # Ждём минуту перед следующей проверкой
                    await asyncio.sleep(60)

                except Exception as e:
                    self.logger.error(f"{Fore.LIGHTRED_EX}Ошибка в цикле автоподнятия товаров: {Fore.WHITE}{e}", exc_info=True)
                    await asyncio.sleep(60)

        async def auto_reminder_loop():
            await check_auto_reminders_task(
                account=lambda: self.account if self.is_connected else None,
                send_message_callback=self.send_message,
                get_config_callback=lambda: self.config
            )

        self._background_loops_started = True
        try:
            run_async_in_thread(self.playerok_bot_start)
            run_async_in_thread(listener_loop)
            run_async_in_thread(auto_raise_items_loop)
            run_async_in_thread(auto_reminder_loop)
        except Exception:
            self._background_loops_started = False
            raise

    def _should_send_greeting(self, chat_id: str, current_message_id: str = None) -> bool:
        """
        Проверяет, нужно ли отправлять приветственное сообщение,
        анализируя историю чата.

        :param chat_id: ID чата.
        :param current_message_id: ID текущего сообщения (исключается из проверки).
        :return: True если нужно отправить приветствие, False если нет.
        """
        import time
        from datetime import datetime

        # Проверяем, включены ли приветствия
        first_message_config = self.messages.get("first_message", {})
        if not first_message_config.get("enabled", True):
            return False

        # Получаем cooldown в днях
        cooldown_days = first_message_config.get("cooldown_days", 7)
        cooldown_seconds = cooldown_days * 24 * 60 * 60

        try:
            # Получаем последние сообщения чата (достаточно небольшого количества)
            messages_list = self.account.get_chat_messages(chat_id, count=10)

            if not messages_list or not messages_list.messages:
                # Нет истории - первое сообщение, отправляем приветствие
                return True

            # Ищем предыдущее сообщение от пользователя (не от нас и не текущее)
            previous_user_message = None
            for msg in messages_list.messages:
                # Пропускаем текущее сообщение
                if current_message_id and msg.id == current_message_id:
                    continue

                # Проверяем наличие user перед доступом к id
                # (системные сообщения могут не иметь поля user)
                if not msg.user:
                    continue

                # Ищем сообщение НЕ от нас (от покупателя)
                if msg.user.id != self.account.id:
                    previous_user_message = msg
                    break

            if not previous_user_message:
                # Нет предыдущих сообщений от пользователя - отправляем приветствие
                return True

            # Проверяем, сколько времени прошло с предыдущего сообщения
            msg_time = previous_user_message.created_at
            if isinstance(msg_time, datetime):
                time_diff = time.time() - msg_time.timestamp()
            elif isinstance(msg_time, str):
                # ISO строка формата '2026-01-26T16:23:22.208Z'
                try:
                    dt = datetime.fromisoformat(msg_time.replace('Z', '+00:00'))
                    time_diff = time.time() - dt.timestamp()
                except:
                    return False
            else:
                # Числовой timestamp
                time_diff = time.time() - float(msg_time)

            # Если прошло больше cooldown - отправляем приветствие
            return time_diff >= cooldown_seconds

        except Exception as e:
            self.logger.warning(f"Ошибка при проверке истории чата для приветствия: {e}")
            # При ошибке лучше не отправлять, чтобы не спамить
            return False

    def _should_send_greeting_with_deal(self, chat_id: str, event: NewDealEvent) -> bool:
        """
        Проверяет, нужно ли отправлять приветственное сообщение при получении новой сделки.

        :param chat_id: ID чата.
        :param event: ивент сделки.
        :return: True если нужно отправить приветствие, False если нет.
        """


        # Проверяем, включены ли приветствия
        first_message_config = self.messages.get("first_message", {})
        if not first_message_config.get("enabled", True):
            return False
        else:
            #todo возможно починить и вренуть логику с кулдауном
            return True

        # Получаем cooldown в днях
        cooldown_days = first_message_config.get("cooldown_days", 7)
        cooldown_seconds = cooldown_days * 24 * 60 * 60

        try:
            # Получаем последние сообщения чата (достаточно небольшого количества)
            messages_list = self.account.get_chat_messages(chat_id, count=10)

            if not messages_list or len(messages_list.messages) <= 1:
                # в чате только увед о сделке
                return True

            # Ищем предыдущее сообщение от пользователя
            for msg in messages_list.messages:
                # Пропускаем текущее сообщение
                msg_time = datetime.fromisoformat(msg.created_at.replace("Z", "+00:00"))
                deal_time = datetime.fromisoformat(event.deal.created_at.replace("Z", "+00:00"))

                if deal_time > msg_time:
                    # мы поймали самое последнее сообщение до сделки
                    time_diff = deal_time - msg_time
                    if time_diff.total_seconds() > cooldown_seconds:
                        return True
                    else:
                        return False
            return True

        except Exception as e:
            self.logger.warning(f"Ошибка при проверке истории чата для приветствия: {e}")
            # При ошибке лучше не отправлять, чтобы не спамить
            return False

    def msg(self, message_name: str, messages_config_name: str = "messages",
            messages_data: dict = DATA, **kwargs) -> str | None:
        """
        Получает отформатированное сообщение из словаря сообщений.

        :param message_name: Наименование сообщения в словаре сообщений (ID).
        :type message_name: `str`

        :param messages_config_name: Имя файла конфигурации сообщений.
        :type messages_config_name: `str`

        :param messages_data: Словарь данных конфигурационных файлов.
        :type messages_data: `dict` or `None`

        :return: Отформатированное сообщение или None, если сообщение выключено.
        :rtype: `str` or `None`
        """
        # Проверяем глобальный переключатель автоответа
        if not self.config["playerok"].get("auto_response_enabled", True):
            return None

        messages = sett.get(messages_config_name, messages_data) or {}
        mess = messages.get(message_name, {})
        if not mess.get("enabled"):
            return None
        message_lines: list[str] = mess.get("text", [])
        if not message_lines:
            self.logger.warning(f"Сообщение {message_name} пустое")
            return None
        try:
            return format_template("\n".join(str(line) for line in message_lines), **kwargs)
        except Exception as e:
            self.logger.error(f"Не удалось отформатировать сообщение {message_name}: {e}")
            return None


    def refresh_account(self):
        if not self.is_connected or self.account is None:
            return
        self.account = self.playerok_account = self.account.get()

    def check_banned(self):
        if not self.is_connected or self.account is None:
            return
        user = self.account.get_user(self.account.id)
        if user.is_blocked:
            self.logger.critical(f"")
            self.logger.critical(f"{Fore.LIGHTRED_EX}Ваш Playerok аккаунт был заблокирован! К сожалению, я не могу продолжать работу на заблокированном аккаунте...")
            self.logger.critical(f"Напишите в тех. поддержку Playerok, чтобы узнать причину бана и как можно быстрее решить эту проблему.")
            self.logger.critical(f"")
            shutdown()

    def send_message(self, chat_id: str, text: str | None = None, photo_file_path: str | None = None,
                     mark_chat_as_read: bool = None, exclude_watermark: bool = False, max_attempts: int = 3,
                     images: list[str | bytes] | None = None) -> types.ChatMessage:
        """
        Отправляет сообщение в чат Playerok.

        :param images: Картинки (пути к файлам или байты) — уйдут одним сообщением вместе с `text`.
            Если картинки отправить не удалось, текст всё равно будет отправлен.
        """
        if not self.is_connected or self.account is None:
            return None
        images = [image for image in (images or []) if image]
        if not text and not photo_file_path and not images:
            return None
        text = text if text else ''
        # Определяем нужно ли помечать чат как прочитанный
        should_mark_as_read = (self.config["playerok"]["read_chat"]["enabled"] or False) if mark_chat_as_read is None else mark_chat_as_read

        # Помечаем чат как прочитанный ПЕРЕД отправкой сообщения (если включено)
        if should_mark_as_read:
            try:
                self.account.mark_chat_as_read(chat_id)
            except Exception as e:
                self.logger.warning(f"Не удалось пометить чат {chat_id} как прочитанный: {e}")

        # Водяной знак добавляется один раз до цикла: раньше он приклеивался
        # на каждой повторной попытке и уходил покупателю дважды/трижды.
        if (
            text
            and self.config["playerok"]["watermark"]["enabled"]
            and self.config["playerok"]["watermark"]["value"]
            and not exclude_watermark
        ):
            text = f"{self.config['playerok']['watermark']['value']}\n\n{text}"

        if images:
            return self._send_message_with_images(chat_id, text, images, max_attempts)

        return self._send_with_retries(
            lambda: self.account.send_message(chat_id, text, photo_file_path, mark_chat_as_read=False),
            chat_id, text, max_attempts, has_media=bool(photo_file_path),
        )

    def _remember_sent(self, chat_id: str, message: Any) -> None:
        msg_id = getattr(message, "id", None)
        if not msg_id:
            return
        with self._sent_ids_lock:
            self._sent_ids.setdefault(chat_id, deque(maxlen=30)).append(msg_id)

    def _find_sent_message(
        self,
        chat_id: str,
        text: str | None,
        has_media: bool,
        started: float,
    ) -> types.ChatMessage | None:
        """Проверяет последние 10 сообщений чата: вдруг сообщение уже дошло до Playerok, несмотря на таймаут."""
        if self.account is None:
            return None
        try:
            messages = self.account.get_chat_messages(chat_id, 10).messages
        except Exception as check_err:
            self.logger.debug(f"Не удалось проверить чат {chat_id} после сбоя отправки: {safe_error(check_err)}")
            return None

        with self._sent_ids_lock:
            known_ids = set(self._sent_ids.get(chat_id, ()))

        clock_offset = float(getattr(self.account, "clock_offset", 0.0) or 0.0)
        cutoff = started + clock_offset - SENT_LOOKBACK
        expected_text = _norm_text(text) if text else ""
        my_id = getattr(self.account, "id", None)

        for msg in messages:
            if not msg or not getattr(msg, "id", None) or msg.id in known_ids:
                continue
            msg_user_id = getattr(getattr(msg, "user", None), "id", None)
            if my_id and msg_user_id and msg_user_id != my_id:
                continue
            msg_ts = _iso_timestamp(getattr(msg, "created_at", None))
            if msg_ts is not None and msg_ts < cutoff:
                continue
            msg_text = _norm_text(getattr(msg, "text", None))
            if expected_text:
                if msg_text != expected_text:
                    continue
            elif has_media:
                has_attach = bool(getattr(msg, "file", None)) or bool(
                    getattr(getattr(msg, "images", None), "image_list", None)
                )
                if not has_attach:
                    continue
            return msg
        return None

    # Сразу после первой покупки у продавца Playerok может ответить NOT_FOUND на сообщение
    # в новый чат: сделка уже пришла, а чат появляется в базе Playerok через несколько секунд.
    # Ошибка значит, что сообщение не создано, поэтому повтор не приведёт к дублю.
    CHAT_NOT_FOUND_RETRY_DELAYS = (2, 3, 5, 8)

    def _wait_if_chat_not_found(self, error: Exception, chat_id: str, retry_no: int) -> bool:
        """True — Playerok ответил NOT_FOUND: подождали, запрос можно повторить."""
        if not isinstance(error, plapi_exceptions.RequestError):
            return False
        if str(getattr(error, "error_code", "")).upper() != "NOT_FOUND":
            return False
        if retry_no >= len(self.CHAT_NOT_FOUND_RETRY_DELAYS):
            return False
        delay = self.CHAT_NOT_FOUND_RETRY_DELAYS[retry_no]
        self.logger.warning(
            f"{Fore.YELLOW}Playerok пока не нашёл чат {chat_id} (NOT_FOUND, так бывает сразу после новой сделки) — "
            f"повторю через {delay} сек ({retry_no + 1}/{len(self.CHAT_NOT_FOUND_RETRY_DELAYS)})"
        )
        time.sleep(delay)
        return True

    def _send_with_retries(
        self,
        send_func,
        chat_id: str,
        text: str | None,
        max_attempts: int = 3,
        has_media: bool = False,
    ):
        ix = 0
        not_found_retries = 0
        started = time.time()
        last_err: Exception | None = None
        while ix < max_attempts:
            try:
                # mark_chat_as_read=False: чат уже помечен в send_message
                sent = send_func()
                self._remember_sent(chat_id, sent)
                return sent
            except (plapi_exceptions.UnauthorizedError, plapi_exceptions.CloudflareDetectedException) as e:
                last_err = e
                break
            except Exception as e:
                last_err = e
                if self._wait_if_chat_not_found(e, chat_id, not_found_retries):
                    not_found_retries += 1
                    continue
                if _maybe_delivered(e):
                    # Ответ не пришёл, но сообщение могло дойти — проверяем чат, чтобы не задвоить
                    time.sleep(2)
                    found = self._find_sent_message(chat_id, text, has_media, started)
                    if found is not None:
                        self.logger.info(
                            f"Сообщение в чат {chat_id} дошло, хотя Playerok не ответил ({safe_error(e)})"
                        )
                        self._remember_sent(chat_id, found)
                        return found
                    ix += 1
                    if ix < max_attempts:
                        self.logger.warning(
                            f"⚠️ Сбой при отправке сообщения в чат {chat_id} ({safe_error(e)}), "
                            f"в чате его нет — повтор {ix + 1}/{max_attempts}"
                        )
                        time.sleep(2)
                        continue
                    break
                if isinstance(e, plapi_exceptions.RequestFailedError):
                    self.logger.error(f'Ошибка при отправке сообщения\n{safe_error(e)}\n{ix + 1}/{max_attempts} попытка')
                    ix += 1
                    if ix < max_attempts:
                        time.sleep(4)
                    continue
                break
        preview = text.replace('\n', '').strip() if text else 'БЕЗ ТЕКСТА'
        self.logger.error(
            f"{Fore.LIGHTRED_EX}Не удалось отправить сообщение {Fore.LIGHTWHITE_EX}«{preview}» "
            f"{Fore.LIGHTRED_EX}в чат {Fore.LIGHTWHITE_EX}{chat_id}{Fore.LIGHTRED_EX}: {Fore.WHITE}{safe_error(last_err)}"
        )
        return None

    def _send_message_with_images(self, chat_id: str, text: str, images: list[str | bytes], max_attempts: int = 3):
        """
        Текст + картинки одним сообщением: картинки загружаются во временное хранилище чата,
        затем уходит сообщение с их ID. Если Playerok этот способ не принял — картинки уходят
        старым способом по одной, а текст отдельным сообщением. Текст отправляется в любом случае.
        """
        image_ids: list[str] = []
        new_way_error: Exception | None = None
        not_found_retries = 0
        for image in images:
            ix = 0
            while ix < max_attempts:
                try:
                    image_ids.append(self.account.upload_image(chat_id, image).id)
                    new_way_error = None
                    break
                except Exception as e:
                    new_way_error = e
                    if self._wait_if_chat_not_found(e, chat_id, not_found_retries):
                        not_found_retries += 1
                        continue
                    ix += 1
                    if ix < max_attempts:
                        time.sleep(2)
            if new_way_error is not None:
                break

        if new_way_error is None:
            ix = 0
            started = time.time()
            while ix < max_attempts:
                try:
                    sent = self.account.send_message(chat_id, text or None, image_ids=image_ids, mark_chat_as_read=False)
                    self._remember_sent(chat_id, sent)
                    return self._check_attached_images(chat_id, text, images, sent, max_attempts)
                except (plapi_exceptions.UnauthorizedError, plapi_exceptions.CloudflareDetectedException) as e:
                    new_way_error = e
                    break
                except Exception as e:
                    new_way_error = e
                    if self._wait_if_chat_not_found(e, chat_id, not_found_retries):
                        not_found_retries += 1
                        continue
                    if _maybe_delivered(e):
                        time.sleep(2)
                        found = self._find_sent_message(chat_id, text, True, started)
                        if found is not None:
                            self.logger.info(
                                f"Сообщение с картинками в чат {chat_id} дошло, хотя Playerok не ответил ({safe_error(e)})"
                            )
                            self._remember_sent(chat_id, found)
                            return self._check_attached_images(chat_id, text, images, found, max_attempts)
                    if isinstance(e, (plapi_exceptions.RequestFailedError, plapi_exceptions.RequestOutcomeUnknownError, plapi_exceptions.CurlTimeoutError)):
                        ix += 1
                        if ix < max_attempts:
                            time.sleep(4)
                        continue
                    break

        self.logger.warning(
            f"{Fore.YELLOW}Не удалось отправить картинки ({len(images)} шт.) одним сообщением в чат {chat_id}: "
            f"{safe_error(new_way_error)}. Отправляю их по одной старым способом"
        )
        last_image_message = None
        failed_images = 0
        for image in images:
            sent_image = self._send_with_retries(
                lambda image=image: self.account.send_message(chat_id, photo_file_path=image, mark_chat_as_read=False),
                chat_id, "картинка", max_attempts,
            )
            if sent_image is None:
                failed_images += 1
            else:
                last_image_message = sent_image
        if failed_images:
            self.logger.error(
                f"{Fore.LIGHTRED_EX}Не удалось отправить {failed_images} из {len(images)} картинок в чат {chat_id}"
                + (" — текст отправляю без них" if text else "")
            )

        if text:
            return self._send_with_retries(
                lambda: self.account.send_message(chat_id, text, mark_chat_as_read=False),
                chat_id, text, max_attempts,
            )
        return last_image_message

    @staticmethod
    def _attached_images_count(message) -> int | None:
        """Сколько картинок Playerok прикрепил к сообщению (None — ответ не позволяет понять)."""
        if message is None:
            return None
        image_list = getattr(getattr(message, "images", None), "image_list", None)
        count = len(image_list) if isinstance(image_list, list) else 0
        if getattr(message, "file", None) is not None:
            count += 1
        return count

    def _check_attached_images(self, chat_id: str, text: str, images: list, sent, max_attempts: int = 3):
        """
        Проверяет по ответу Playerok, что картинки прикрепились к сообщению.
        Если сообщение с текстом ушло без картинок — отправляет их отдельным сообщением.
        """
        attached = self._attached_images_count(sent)
        if attached is None or attached >= len(images):
            self.logger.info(f"🖼 Отправил сообщение с картинками в чат {chat_id}: прикреплено {attached if attached is not None else '?'} из {len(images)}")
            return sent
        if not text:
            self.logger.warning(
                f"{Fore.YELLOW}Playerok вернул сообщение с {attached} из {len(images)} картинок (чат {chat_id}) — "
                "повторно не отправляю, проверьте чат"
            )
            return sent
        self.logger.warning(
            f"{Fore.YELLOW}Playerok принял сообщение с текстом, но прикрепил {attached} из {len(images)} картинок "
            f"(чат {chat_id}) — отправляю картинки отдельным сообщением"
        )
        try:
            ids = [self.account.upload_image(chat_id, image).id for image in images]
            images_message = self.account.send_message(chat_id, None, image_ids=ids, mark_chat_as_read=False)
            self.logger.info(
                f"🖼 Отправил картинки отдельным сообщением в чат {chat_id}: прикреплено "
                f"{self._attached_images_count(images_message)} из {len(images)}"
            )
        except Exception as e:
            self.logger.warning(f"{Fore.YELLOW}Не удалось отправить картинки отдельным сообщением: {e}. Пробую старый способ")
            for image in images:
                self._send_with_retries(
                    lambda image=image: self.account.send_message(chat_id, photo_file_path=image, mark_chat_as_read=False),
                    chat_id, "картинка", max_attempts,
                )
        return sent

    def _auto_response_config(self, message_name: str, messages_config_name: str = "messages",
                              messages_data: dict = DATA) -> dict | None:
        """Настройки автоответа, если он включён (и включён общий переключатель автоответа)."""
        if not self.config["playerok"].get("auto_response_enabled", True):
            return None
        messages = sett.get(messages_config_name, messages_data) or {}
        mess = messages.get(message_name, {})
        if not isinstance(mess, dict) or not mess.get("enabled"):
            return None
        return mess

    def msg_images(self, message_name: str, messages_config_name: str = "messages",
                   messages_data: dict = DATA) -> list[str]:
        """
        Пути к картинкам автоответа (только те, что есть на диске).
        Пустой список, если автоответ выключен или картинок нет.
        """
        mess = self._auto_response_config(message_name, messages_config_name, messages_data)
        if mess is None:
            return []
        refs = mess.get("images") or []
        paths_ = existing_image_paths(refs)
        lost = missing_refs(refs)
        if lost:
            self.logger.warning(f"Автоответ {message_name}: не найдены файлы картинок {', '.join(lost)} — отправлю без них")
        return paths_

    def send_auto_response(self, chat_id: str, message_name: str, /, **kwargs) -> types.ChatMessage | None:
        """
        Отправляет автоответ: текст и/или картинки одним сообщением.
        Ничего не отправляет, если автоответ выключен или в нём нет ни текста, ни картинок.

        chat_id и message_name — только позиционные: в kwargs (подстановках для текста)
        тоже бывает chat_id, и он не должен конфликтовать с чатом получателя.
        """
        mess = self._auto_response_config(message_name)
        if mess is None:
            return None
        images = self.msg_images(message_name)
        text = None
        if [line for line in mess.get("text", []) if str(line).strip()]:
            text = self.msg(message_name, **kwargs)
        if not text and not images:
            self.logger.warning(f"Автоответ {message_name} включён, но в нём нет ни текста, ни картинок")
            return None
        return self.send_message(chat_id, text, images=images)

    def _is_item_in_restore_scope(self, item_name: str | None) -> bool:
        item_name_lower = str(item_name or "").strip().lower()
        if not item_name_lower:
            return False

        auto_restore_items = self.auto_restore_items if isinstance(self.auto_restore_items, dict) else {}

        included = any(
            any(
                phrase_lower in item_name_lower or item_name_lower == phrase_lower
                for phrase_lower in (
                    str(phrase).strip().lower()
                    for phrase in included_item
                )
                if phrase_lower
            )
            for included_item in auto_restore_items.get("included", [])
            if isinstance(included_item, list)
        )
        excluded = any(
            any(
                phrase_lower in item_name_lower or item_name_lower == phrase_lower
                for phrase_lower in (
                    str(phrase).strip().lower()
                    for phrase in excluded_item
                )
                if phrase_lower
            )
            for excluded_item in auto_restore_items.get("excluded", [])
            if isinstance(excluded_item, list)
        )

        auto_restore_cfg = self.config.get("playerok", {}).get("auto_restore_items", {})
        all_mode = bool(auto_restore_cfg.get("all", True))

        return (all_mode and not excluded) or ((not all_mode) and included)

    def restore_item(self, item: Item | types.MyItem | types.ItemProfile) -> bool:
        if not self.is_connected or self.account is None:
            return False

        item_name = str(getattr(item, "name", "") or "")
        if not self._is_item_in_restore_scope(item_name):
            return False

        try:
            try:
                full_item: types.MyItem = self.account.get_item(item.id)
            except Exception:
                full_item = item

            if getattr(full_item, "keep_in_sale", None):
                self.logger.info(
                    f"{Fore.LIGHTWHITE_EX}«{item_name or full_item.id}» {Fore.WHITE}— включено «Оставлять в продаже», "
                    "восстанавливать не нужно"
                )
                return False

            lost_fields = getattr(full_item, "unparsed_fields", ())
            if lost_fields:
                self.logger.warning(
                    f"{Fore.YELLOW}Товар «{item_name or full_item.id}» прочитан частично "
                    f"(поля: {', '.join(lost_fields)}) — продолжаю публикацию без пересоздания лота"
                )

            time.sleep(1)
            item_price = getattr(full_item, "raw_price", None)
            if item_price is None:
                item_price = getattr(full_item, "price", None)
            if item_price is None:
                item_price = 0

            priority_statuses = self.account.get_item_priority_statuses(full_item.id, item_price)
            if not priority_statuses:
                raise Exception("Нету статусов приоритета у предмета!")

            try:
                priority_status = [status for status in priority_statuses if status.type is PriorityTypes.DEFAULT or status.price == 0][0]
            except IndexError:
                priority_status = priority_statuses[0]

            time.sleep(1)
            new_item = self.account.publish_item(full_item.id, priority_status.id)

            if new_item.status is ItemStatuses.PENDING_APPROVAL or new_item.status is ItemStatuses.APPROVED:
                self.logger.info(f"{Fore.LIGHTWHITE_EX}«{item_name or full_item.id}» {Fore.WHITE}— {Fore.YELLOW}товар восстановлен")
                if getattr(priority_status, "price", None) is not None:
                    self._record_raise_async(priority_status.price, item_name or getattr(full_item, "name", None))
                return True

            self.logger.error(
                f"{Fore.LIGHTRED_EX}Не удалось восстановить предмет «{item_name or full_item.id}». "
                f"Его статус: {Fore.WHITE}{new_item.status.name}"
            )
            return False
        except Exception as e:
            self.logger.error(
                f"{Fore.LIGHTRED_EX}При восстановлении предмета «{item_name or getattr(item, 'id', '?')}» "
                f"произошла ошибка: {Fore.WHITE}{safe_error(e)}"
            )
            return False

    def restore_expired_items(self):
        if not self.is_connected or self.account is None:
            return

        try:
            restored_item_ids: set[str] = set()
            expired_items = self.get_my_items(statuses=[ItemStatuses.EXPIRED])

            for item in expired_items:
                item_id = str(getattr(item, "id", "") or "")
                if not item_id or item_id in restored_item_ids:
                    continue

                restored_item_ids.add(item_id)
                self.restore_item(item)
                time.sleep(0.5)
        except Exception as e:
            self.logger.error(f"{Fore.LIGHTRED_EX}Ошибка при восстановлении истёкших предметов: {Fore.WHITE}{safe_error(e)}")

    def _sold_item(self, item_id: str | None, slug: str | None):
        """
        Получает товар по id; если в сделке оказалась копия товара со своим id
        (Playerok возвращает NOT_FOUND), ищет исходное объявление по slug.
        """
        if not self.account:
            return None
        clean_id = str(item_id or "").strip() or None
        clean_slug = str(slug or "").strip() or None
        if clean_id:
            try:
                return self.account.get_item(id=clean_id)
            except plapi_exceptions.RequestError as e:
                code = str(getattr(e, "error_code", "") or "").upper()
                if not clean_slug or code not in ("NOT_FOUND", "ITEM_NOT_FOUND"):
                    raise
                return self.account.get_item(slug=clean_slug)
        if clean_slug:
            return self.account.get_item(slug=clean_slug)
        return None

    def _enqueue_after_sale_restore(self, item: Item):
        """Ставит проданный товар в единую очередь автовосстановления без дублей и гонок."""
        dedup_key = str(
            getattr(item, "id", None)
            or getattr(item, "slug", None)
            or getattr(item, "name", None)
            or ""
        ).strip()
        with self._after_sale_lock:
            if dedup_key and dedup_key in self._after_sale_pending:
                self.logger.debug(f"Товар «{getattr(item, 'name', dedup_key)}» уже в очереди автовосстановления")
                return
            if dedup_key:
                self._after_sale_pending.add(dedup_key)
            if not self._after_sale_worker_started:
                self._after_sale_worker_started = True
                self._start_daemon_thread(self._after_sale_worker, name="after-sale-restore")
        self._after_sale_queue.put((dedup_key, item))

    def _after_sale_worker(self):
        while True:
            dedup_key, item = self._after_sale_queue.get()
            try:
                self.restore_last_sold_item(item)
            except Exception as e:
                self.logger.error(
                    f"{Fore.LIGHTRED_EX}Ошибка в очереди автовосстановления «{getattr(item, 'name', '?')}»: "
                    f"{Fore.WHITE}{safe_error(e)}"
                )
            finally:
                if dedup_key:
                    with self._after_sale_lock:
                        self._after_sale_pending.discard(dedup_key)
                self._after_sale_queue.task_done()

    def _kept_in_sale_lot(self, item_name: str | None):
        """
        Активный лот аккаунта с тем же названием и включённым «Оставлять в продаже».
        Такой лот после покупки не уходит в проданные — восстанавливать нечего.
        """
        name = (item_name or "").strip()
        if not name:
            return None
        same_name = [
            lot for lot in self.get_my_items(statuses=[ItemStatuses.APPROVED])
            if (getattr(lot, "name", None) or "").strip() == name
        ]
        for lot in same_name:
            try:
                full_lot = self.account.get_item(lot.id)
            except Exception as e:
                self.logger.debug(f"Не удалось получить лот {lot.id} для проверки «Оставлять в продаже»: {e}")
                continue
            if getattr(full_lot, "keep_in_sale", None):
                return full_lot
        return None

    def restore_last_sold_item(self, item: Item):
        """
        Восстанавливает последний проданный предмет.

        :param item: Объект предмета, который нужно восстановить.
        :type item: `playerokapi.types.Item`
        """
        if not self.is_connected or self.account is None:
            return

        item_id = getattr(item, "id", None)
        item_slug = getattr(item, "slug", None)
        item_name = str(getattr(item, "name", "") or "")

        # Быстрый точный поиск по id (с фолбэком по slug для копий товара) — не путает лоты с одинаковым названием
        target_item = None
        if item_id or item_slug:
            for attempt in range(3):
                try:
                    loaded = self._sold_item(item_id, item_slug)
                    if loaded is not None:
                        if getattr(loaded, "keep_in_sale", None):
                            self.logger.info(
                                f"{Fore.LIGHTWHITE_EX}«{item_name or loaded.id}» {Fore.WHITE}— включено «Оставлять в продаже», "
                                f"лот остался в продаже, восстанавливать не нужно"
                            )
                            return
                        if getattr(loaded, "status", None) is ItemStatuses.SOLD:
                            target_item = loaded
                            break
                except Exception as e:
                    self.logger.debug(
                        f"Прямой поиск проданного товара «{item_name or item_id}» "
                        f"(попытка {attempt + 1}/3): {safe_error(e)}"
                    )
                if attempt < 2:
                    time.sleep(3)

        if target_item is None:
            try:
                kept_lot = self._kept_in_sale_lot(item_name)
            except Exception as e:
                kept_lot = None
                self.logger.warning(
                    f"Не удалось проверить «Оставлять в продаже» у товара {item_name}: {safe_error(e)} — восстанавливаю как обычно"
                )
            if kept_lot is not None:
                self.logger.info(
                    f"{Fore.LIGHTWHITE_EX}«{item_name}» {Fore.WHITE}— включено «Оставлять в продаже», "
                    f"лот остался в продаже, восстанавливать не нужно"
                )
                return

        try:
            if target_item is None:
                profile = None
                for i in range(5):
                    try:
                        profile = self.account.get_user(id=self.account.id)
                        break
                    except Exception as e:
                        if i == 4:
                            raise e
                        time.sleep(3)

                attempts = 6
                attempts_delay = 4
                _item = []
                for i in range(attempts):
                    items = profile.get_items(count=24, statuses=[ItemStatuses.SOLD]).items
                    _item = [profile_item for profile_item in items if profile_item.name == item_name]
                    if _item:
                        break
                    # Проданный товар появляется в списке не сразу — промежуточные попытки не шумят в консоли
                    self.logger.debug(
                        f'Не нашёл товар {item_name} для востановления на нашём аккаунте, '
                        f'попытка {i + 1}/{attempts}'
                    )
                    time.sleep((i + 1) * attempts_delay)

                if len(_item) <= 0:
                    self.logger.error(f'Не нашёл товар {item_name} для востановления на нашём аккаунте')
                    return
                try:
                    target_item = self.account.get_item(_item[0].id)
                except Exception:
                    target_item = _item[0]

            if getattr(target_item, "keep_in_sale", None):
                self.logger.info(
                    f"{Fore.LIGHTWHITE_EX}«{target_item.name}» {Fore.WHITE}— включено «Оставлять в продаже», "
                    f"лот остался в продаже, восстанавливать не нужно"
                )
                return

            lost_fields = getattr(target_item, "unparsed_fields", ())
            if lost_fields:
                self.logger.warning(
                    f"{Fore.YELLOW}Товар «{target_item.name}» прочитан частично "
                    f"(поля: {', '.join(lost_fields)}) — продолжаю публикацию без пересоздания лота"
                )

            priority_statuses = None
            for i in range(5):
                try:
                    item_price = getattr(target_item, "raw_price", None)
                    if item_price is None:
                        item_price = getattr(target_item, "price", 0)
                    priority_statuses = self.account.get_item_priority_statuses(target_item.id, item_price)
                    break
                except Exception as e:
                    if i == 4:
                        raise e
                    time.sleep(3)

            if not priority_statuses:
                raise Exception('Нету статусов приоритета у предмета!')

            try:
                priority_status = [status for status in priority_statuses if status.type is PriorityTypes.DEFAULT or status.price == 0][0]
            except IndexError:
                priority_status = [status for status in priority_statuses][0]

            new_item = None
            publish_attempts = 3
            publish_delay = 3
            for i in range(publish_attempts):
                try:
                    new_item = self.account.publish_item(target_item.id, priority_status.id)
                    if new_item:
                        break
                    time.sleep(publish_delay)
                except Exception as e:
                    self.logger.error(
                        f"{Fore.LIGHTRED_EX}Неудачная попытка востановления предмета {i+1}/{publish_attempts} «{target_item.name}» произошла ошибка: {Fore.WHITE}{safe_error(e)}")
                    time.sleep(publish_delay)

            if new_item is None:
                self.logger.error(f"{Fore.LIGHTRED_EX}Не удалось восстановить предмет «{target_item.name}»: все попытки публикации не удались")
            elif new_item.status is ItemStatuses.PENDING_APPROVAL or new_item.status is ItemStatuses.APPROVED:
                self.logger.info(f"{Fore.LIGHTWHITE_EX}«{target_item.name}» {Fore.WHITE}— {Fore.YELLOW}товар восстановлен")
                # Учитываем стоимость автовосстановления (если цена статуса доступна).
                if getattr(priority_status, "price", None) is not None:
                    self._record_raise_async(priority_status.price, target_item.name)
            else:
                self.logger.error(f"{Fore.LIGHTRED_EX}Не удалось восстановить предмет «{new_item.name}». Его статус: {Fore.WHITE}{new_item.status.name}")
        except Exception as e:
            self.logger.error(f"{Fore.LIGHTRED_EX}При восстановлении предмета «{item_name or getattr(item, 'id', '?')}» произошла ошибка: {Fore.WHITE}{safe_error(e)}")

    async def _auto_raise_packs_tick(self):
        """Один круг автоподнятия в режиме «Паки»: каждый пак поднимает свои лоты по своему расписанию."""
        packs = [pack for pack in raise_packs.load_packs() if raise_packs.is_working(pack)]
        if not packs:
            return

        now_msk = get_msk_now()
        msk_date = now_msk.strftime("%Y-%m-%d")
        now_minutes = now_msk.hour * 60 + now_msk.minute
        cleanup_completed_timings(msk_date)
        # Номер круга: «две проверки подряд» в режиме «По позиции» — это два соседних круга
        tick = getattr(self, "_raise_position_tick", 0) + 1
        self._raise_position_tick = tick

        # Паки, которым сейчас пора: интервальные — всегда (интервал проверяется по каждому лоту),
        # по таймингу — если до ближайшего тайминга не больше 5 минут и сегодня он ещё не выполнялся,
        # по позиции — если сейчас действует участок расписания с местом и нет паузы после изменений
        due_ids: set[str] = set()
        due_timings: dict[str, str] = {}
        position_segments: dict[str, dict] = {}
        for pack in packs:
            if pack["mode"] == raise_packs.MODE_TIMING:
                timing = raise_packs.due_timing(pack["timings"], now_minutes)
                if timing is None or is_pack_timing_completed(msk_date, pack["id"], timing):
                    continue
                due_timings[pack["id"]] = timing
            elif pack["mode"] == raise_packs.MODE_POSITION:
                if raise_packs.pause_left_seconds(pack) > 0:
                    continue
                segment = raise_packs.active_segment(pack["position_schedule"], now_minutes)
                if segment is None or segment["position"] is None:
                    continue
                position_segments[pack["id"]] = segment
            due_ids.add(pack["id"])
        self._cleanup_position_checks()
        if not due_ids:
            return

        excluded = (self.auto_raise_items or {}).get("excluded", [])
        for item in self.get_my_items(statuses=[ItemStatuses.APPROVED]):
            try:
                if not raise_packs.is_premium(item) or raise_packs.is_excluded(item.name, excluded):
                    continue
                # Лот принадлежит первому включённому паку по списку, под фразы которого подходит
                pack = raise_packs.find_pack_for_item(item.name, packs)
                if pack is None or pack["id"] not in due_ids:
                    continue
                if pack["mode"] == raise_packs.MODE_POSITION:
                    await self._raise_by_position(item, pack, position_segments[pack["id"]], tick)
                    continue
                if pack["mode"] == raise_packs.MODE_INTERVAL and not should_raise_item(item.id, pack["interval_hours"]):
                    continue
                self.logger.info(f"{Fore.CYAN}🔄 Поднимаю товар «{item.name}» (пак «{pack['name']}»)...")
                self.raise_item(item)
                await asyncio.sleep(2)
            except Exception as e:
                self.logger.error(f"{Fore.LIGHTRED_EX}Ошибка при обработке товара «{item.name}»: {Fore.WHITE}{e}", exc_info=True)

        for pack_id, timing in due_timings.items():
            mark_pack_timing_completed(msk_date, pack_id, timing)

    def _position_checks(self) -> dict:
        """Последние проверки мест лотов в режиме «По позиции»: {id лота: {...}}. Хранится в памяти."""
        checks = getattr(self, "_raise_position_checks", None)
        if checks is None:
            checks = self._raise_position_checks = {}
        return checks

    def get_lot_positions(self) -> dict:
        """Копия последних проверенных мест лотов (для Telegram)."""
        return {item_id: dict(entry) for item_id, entry in dict(self._position_checks()).items()}

    def _cleanup_position_checks(self, max_age: float = 24 * 3600):
        checks = self._position_checks()
        border = time.time() - max_age
        for item_id, entry in list(checks.items()):
            if entry.get("checked_at", 0) < border:
                checks.pop(item_id, None)

    async def _raise_by_position(self, item, pack: dict, segment: dict, tick: int):
        """
        Режим «По позиции»: узнаёт место лота в категории и поднимает его, если лот ниже места участка
        две проверки подряд и с его последнего поднятия прошёл кулдаун участка.
        """
        checks = self._position_checks()
        await asyncio.sleep(1)  # пауза между запросами к Playerok
        try:
            place = getattr(self.account.get_item(item.id), "sequence", None)
        except Exception as e:
            self.logger.warning(f"{Fore.YELLOW}Не удалось узнать место товара «{item.name}»: {Fore.WHITE}{e}")
            return
        target = segment["position"]
        previous = checks.get(item.id) or {}
        in_row = (
            previous.get("tick") == tick - 1
            and previous.get("pack_id") == pack["id"]
            and previous.get("marker") == pack["changed_at"]
        )
        if place is None or place <= target:
            streak = 0
        else:
            streak = (previous.get("streak", 0) if in_row else 0) + 1
        entry = {
            "pack_id": pack["id"],
            "marker": pack["changed_at"],
            "tick": tick,
            "name": item.name,
            "position": place,
            "target": target,
            "streak": streak,
            "checked_at": time.time(),
            "raised_at": previous.get("raised_at"),
        }
        checks[item.id] = entry
        if streak < raise_packs.POSITION_STREAK_REQUIRED:
            return
        # Кулдаун участка; паузы после изменения настроек пака в него не засчитываются
        last_raise = get_last_raise_time(item.id)
        if raise_packs.cooldown_left_seconds(pack, last_raise, segment["cooldown_minutes"]) > 0:
            return
        self.logger.info(
            f"{Fore.CYAN}🔄 Поднимаю товар «{item.name}» (пак «{pack['name']}», место {place}, нужно ≤ {target})..."
        )
        if self.raise_item(item):
            entry["streak"] = 0
            entry["raised_at"] = time.time()
        await asyncio.sleep(2)

    def raise_item(self, item: types.ItemProfile) -> bool:
        """
        Поднимает товар (повышает приоритет).

        :param item: Объект товара, который нужно поднять.
        :type item: `playerokapi.types.ItemProfile`
        :return: True если поднятие успешно, False если нет.
        :rtype: `bool`
        """
        if not self.is_connected or self.account is None:
            return False

        try:
            # Получаем полный объект товара
            try:
                full_item: types.MyItem = self.account.get_item(item.id)
            except:
                full_item = item

            # Статусы считаются от цены без скидки (rawPrice): по цене со скидкой Playerok
            # отдаёт статусы другого диапазона и отклоняет их как «некорректные бустеры»
            status_price = getattr(full_item, "raw_price", None)
            if status_price is None:
                status_price = full_item.price

            get_attempts = 5
            get_delay = 3
            last_error = None
            priority_statuses = []
            for attempt in range(get_attempts):
                try:
                    # Получаем статусы приоритета
                    priority_statuses = self.account.get_item_priority_statuses(full_item.id, status_price)
                    break
                except Exception as e:
                    last_error = e
                    time.sleep(get_delay)

            if not priority_statuses and last_error:
                self.logger.error(
                    f"{Fore.LIGHTRED_EX}Не удалось поднять товар «{full_item.name}» после {get_attempts} попыток")
                set_last_raise_time(full_item.id)
                return False

            # PREMIUM, а если Playerok его не вернул — любой платный статус
            current_priority_status = next(
                (status for status in priority_statuses if status.type == PriorityTypes.PREMIUM),
                None,
            ) or next(
                (status for status in priority_statuses if (getattr(status, "price", 0) or 0) > 0),
                None,
            )

            if not current_priority_status:
                self.logger.warning(f"{Fore.YELLOW}Не найден платный статус для поднятия товара «{full_item.name}»")
                # Иначе товар запрашивается заново на каждом круге автоподнятия
                set_last_raise_time(full_item.id)
                return False

            # Поднимаем товар. Повтор — только если Playerok точно отказал:
            # ответ без ошибки значит, что деньги списаны, даже если объект не разобрался.
            publish_attempts = 5
            publish_delay = 3
            for attempt in range(publish_attempts):
                try:
                    self.account.increase_item_priority_status(
                        full_item.id,
                        current_priority_status.id
                    )
                except plapi_exceptions.RequestOutcomeUnknownError as e:
                    self.logger.error(
                        f"{Fore.LIGHTRED_EX}Неизвестно, поднят ли товар «{full_item.name}»: Playerok не ответил "
                        f"({e.reason}). Повторно не поднимаю, чтобы не списать деньги дважды"
                    )
                    set_last_raise_time(full_item.id)
                    return False
                except Exception as e:
                    if isinstance(e, plapi_exceptions.RequestError) and e.error_code == "BAD_REQUEST":
                        # Явный отказ: тот же запрос получит тот же ответ, повтор бесполезен
                        price_range = getattr(current_priority_status, "price_range", None)
                        range_text = (
                            f"{getattr(price_range, 'min', '?')}–{getattr(price_range, 'max', '?')}₽"
                            if price_range else "?"
                        )
                        self.logger.error(
                            f"{Fore.LIGHTRED_EX}Playerok отклонил поднятие товара «{full_item.name}»: {e.error_message}. "
                            f"{Fore.WHITE}Статус «{current_priority_status.name}» за {getattr(current_priority_status, 'price', '?')}₽ "
                            f"(для товаров {range_text}), запрошен для цены {status_price}₽ (цена {full_item.price}₽, "
                            f"без скидки {getattr(full_item, 'raw_price', '?')}₽)"
                        )
                        set_last_raise_time(full_item.id)
                        return False
                    self.logger.error(
                        f"{Fore.LIGHTRED_EX}Неудачная попытка поднятия товара {attempt+1}/{publish_attempts} «{full_item.name}»: {Fore.WHITE}{e}",
                        exc_info=True
                    )
                    if attempt != publish_attempts-1:  # Если это не последняя попытка
                        time.sleep((attempt+1) * publish_delay)
                    continue

                self.logger.info(f"{Fore.LIGHTWHITE_EX}«{full_item.name}» {Fore.WHITE}— {Fore.GREEN}товар поднят")
                # Учитываем стоимость поднятия (если цена статуса доступна).
                if getattr(current_priority_status, "price", None) is not None:
                    self._record_raise_async(current_priority_status.price, full_item.name)

                # Обновляем время последнего поднятия
                set_last_raise_time(full_item.id)

                # Отправляем уведомление в Telegram если включено
                try:
                    if (
                        self.config["playerok"]["tg_logging"]["enabled"]
                        and self.config["playerok"]["tg_logging"].get("events", {}).get("item_raised", False)
                    ):
                        asyncio.run_coroutine_threadsafe(
                            get_telegram_bot().log_event(
                                text=log_text(
                                    title=f'📈 Товар поднят',
                                    text=f"<b>Название:</b> {full_item.name}\n<b>Цена:</b> {full_item.price}₽\n<b>Статус:</b> {current_priority_status.name}"
                                )
                            ),
                            get_telegram_bot_loop()
                        )
                except Exception as e:
                    self.logger.warning(f"Товар «{full_item.name}» поднят, но уведомление в Telegram не отправлено: {e}")

                return True

            # Если все попытки неудачны - обновляем время чтобы не пытаться снова сразу
            self.logger.error(f"{Fore.LIGHTRED_EX}Не удалось поднять товар «{full_item.name}» после {publish_attempts} попыток")
            set_last_raise_time(full_item.id)
            return False

        except Exception as e:
            self.logger.error(f"{Fore.LIGHTRED_EX}При поднятии товара «{item.name}» произошла ошибка: {Fore.WHITE}{e}", exc_info=True)
            # Обновляем время чтобы не пытаться снова сразу
            set_last_raise_time(item.id)
            return False

    def get_my_items(self, statuses: list[ItemStatuses] | None = None) -> list[types.ItemProfile]:
        """
        Получает все предметы аккаунта.

        :param statuses: Статусы, с которыми нужно получать предметы, _опционально_.
        :type statuses: `list[playerokapi.enums.ItemStatuses]` or `None`

        :return: Массив предметов профиля.
        :rtype: `list` of `playerokapi.types.ItemProfile`
        """
        if not self.is_connected or self.account is None:
            return []
        user = self.account.get_user(self.account.id)
        my_items: list[types.ItemProfile] = []
        next_cursor = None
        while True:
            _items = user.get_items(statuses=statuses, after_cursor=next_cursor)
            for _item in _items.items:
                if _item.id not in [item.id for item in my_items]:
                    my_items.append(_item)
            if not _items.page_info.has_next_page:
                break
            next_cursor = _items.page_info.end_cursor
            time.sleep(0.3)
        return my_items


    def log_new_message(self, message: types.ChatMessage, chat: types.Chat):
        plbot = get_playerok_bot()
        if not plbot or not plbot.is_connected or not plbot.account:
            chat_user = message.user.username
        else:
            try: chat_user = [user.username for user in chat.users if user.id != plbot.account.id][0]
            except: chat_user = message.user.username
        ch_header = f"💬 Новое сообщение в чате с {chat_user}"
        self.logger.info(f"{ACCENT_COLOR}{ch_header.replace(chat_user, f'{HIGHLIGHT_COLOR}{chat_user}{ACCENT_COLOR}')}")
        self.logger.info(f"{ACCENT_COLOR}│ {Fore.LIGHTWHITE_EX}{message.user.username}:")
        max_width = shutil.get_terminal_size((80, 20)).columns - 40
        longest_line_len = 0
        text = ""
        if message.text is not None: text = message.text
        elif message.file is not None: text = f"{Fore.LIGHTMAGENTA_EX}Изображение {Fore.WHITE}({message.file.url})"
        image_list = getattr(getattr(message, "images", None), "image_list", None) or []
        if image_list:
            images_line = f"{Fore.LIGHTMAGENTA_EX}🖼 Картинки ({len(image_list)}): {Fore.WHITE}" + " ".join(str(img.url) for img in image_list)
            text = f"{text}\n{images_line}" if text else images_line
        for raw_line in text.split("\n"):
            if not raw_line.strip():
                self.logger.info(f"{ACCENT_COLOR}│")
                continue
            wrapped_lines = textwrap.wrap(raw_line, width=max_width)
            for wrapped in wrapped_lines:
                self.logger.info(f"{ACCENT_COLOR}│ {Fore.WHITE}{wrapped}")
                longest_line_len = max(longest_line_len, len(wrapped.strip()))
        underline_len = max(len(ch_header)-3, longest_line_len+2)
        self.logger.info(f"{ACCENT_COLOR}└{'─'*underline_len}")

    def log_new_deal(self, deal: types.ItemDeal):
        self.logger.info(f"{ACCENT_COLOR}🌊~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~🌊")
        self.logger.info(f"{ACCENT_COLOR}💰 Новая сделка {HIGHLIGHT_COLOR}{deal.id}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Покупатель: {Fore.LIGHTWHITE_EX}{deal.user.username}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Товар: {Fore.LIGHTWHITE_EX}{deal.item.name}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Сумма: {SUCCESS_COLOR}{deal.item.price}₽")
        self.logger.info(f"{ACCENT_COLOR}🌊~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~🌊")

    def log_new_review(self, deal: types.ItemDeal):
        self.logger.info(f"{ACCENT_COLOR}🌊≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈🌊")
        self.logger.info(f"{ACCENT_COLOR}⭐ Новый отзыв по сделке {HIGHLIGHT_COLOR}{deal.id}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Оценка: {Fore.LIGHTYELLOW_EX}{'★' * deal.review.rating or 5} {HIGHLIGHT_COLOR}({deal.review.rating or 5})")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Текст: {Fore.LIGHTWHITE_EX}{deal.review.text}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Оставил: {Fore.LIGHTWHITE_EX}{deal.review.user.username}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Дата: {Fore.LIGHTWHITE_EX}{datetime.fromisoformat(deal.review.created_at).strftime('%d.%m.%Y %H:%M:%S')}")
        self.logger.info(f"{ACCENT_COLOR}🌊≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈≈🌊")

    async def send_new_review_notification(self, deal: types.ItemDeal, chat_id: str):
        """
        Отправляет уведомление о новом отзыве в Telegram.
        Вызывается из системы мониторинга отзывов.

        :param deal: Объект сделки с отзывом
        :param chat_id: ID чата
        """
        # Логируем отзыв в консоль
        self.log_new_review(deal)

        # Проверяем, включены ли уведомления в Telegram
        if not (
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("new_review", True)
        ):
            return

        # Отправляем уведомление в Telegram
        try:
            from tgbot.templates import log_text, log_new_review_kb

            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="✨ Новый отзыв по сделке",
                        text=(
                            f"{self._format_deal_line(deal.id)}\n"
                            f"{self._format_buyer_line(getattr(deal.user, 'username', None))}\n"
                            f"<b>⭐ Оценка:</b> {'⭐' * max(int(deal.review.rating or 0), 0)}\n"
                            f"<b>📝 Оставил:</b> {escape(str(deal.review.creator.username or '—'))}\n"
                            f"<b>💬 Текст:</b> {escape(str(deal.review.text or '—'))}\n"
                            f"<b>📅 Дата:</b> {datetime.fromisoformat(deal.review.created_at).strftime('%d.%m.%Y %H:%M:%S')}"
                        )
                    ),
                    kb=log_new_review_kb(deal.user.username, deal.id, chat_id)
                ),
                get_telegram_bot_loop()
            )
        except Exception as e:
            self.logger.error(f"Ошибка отправки уведомления о новом отзыве в Telegram: {e}")

    # old
    def log_deal_status_changed(self, deal: types.ItemDeal, status_frmtd: str = "Неизвестный"):
        self.logger.info(f"{SECONDARY_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")
        self.logger.info(f"{SECONDARY_COLOR}🔄 Статус сделки {HIGHLIGHT_COLOR}{deal.id} {SECONDARY_COLOR}изменился")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Статус: {HIGHLIGHT_COLOR}{status_frmtd}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Покупатель: {Fore.LIGHTWHITE_EX}{deal.user.username}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Товар: {Fore.LIGHTWHITE_EX}{deal.item.name}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Сумма: {SUCCESS_COLOR}{deal.item.price}₽")
        self.logger.info(f"{SECONDARY_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")

    def log_deal_confirm(self, deal: types.ItemDeal,):
        self.logger.info(f"{SECONDARY_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")
        self.logger.info(f"{SECONDARY_COLOR}✅ Покупатель подтвердил сделку {HIGHLIGHT_COLOR}{deal.id}{SECONDARY_COLOR}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Покупатель: {Fore.LIGHTWHITE_EX}{deal.user.username}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Товар: {Fore.LIGHTWHITE_EX}{deal.item.name}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Сумма: {SUCCESS_COLOR}{deal.item.price}₽")
        self.logger.info(f"{SECONDARY_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")

    def log_deal_rolled_back(self, deal: types.ItemDeal):
        self.logger.info(f"{SECONDARY_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")
        self.logger.info(f"{SECONDARY_COLOR}❌ Произошёл возврат для сделки {HIGHLIGHT_COLOR}{deal.id}{SECONDARY_COLOR}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Покупатель: {Fore.LIGHTWHITE_EX}{deal.user.username}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Товар: {Fore.LIGHTWHITE_EX}{deal.item.name}")
        self.logger.info(f"{ACCENT_COLOR} • {Fore.WHITE}Сумма: {SUCCESS_COLOR}{deal.item.price}₽")
        self.logger.info(f"{SECONDARY_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")


    def log_new_problem(self, deal: types.ItemDeal):
        self.logger.info(f"{HIGHLIGHT_COLOR}🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘")
        self.logger.info(f"{HIGHLIGHT_COLOR}⚠️ Новая жалоба в сделке {Fore.LIGHTWHITE_EX}{deal.id}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Оставил: {Fore.LIGHTWHITE_EX}{deal.user.username}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Товар: {Fore.LIGHTWHITE_EX}{deal.item.name}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Сумма: {SUCCESS_COLOR}{deal.item.price}₽")
        self.logger.info(f"{HIGHLIGHT_COLOR}🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘 🆘")

    def log_problem_resolved(self, deal: types.ItemDeal):
        self.logger.info(f"{HIGHLIGHT_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")
        self.logger.info(f"{HIGHLIGHT_COLOR}🥰 Проблема в сделке {Fore.LIGHTWHITE_EX}{deal.id} разрешена!")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Покупатель: {Fore.LIGHTWHITE_EX}{deal.user.username}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Товар: {Fore.LIGHTWHITE_EX}{deal.item.name}")
        self.logger.info(f"{SECONDARY_COLOR} • {Fore.WHITE}Сумма: {SUCCESS_COLOR}{deal.item.price}₽")
        self.logger.info(f"{HIGHLIGHT_COLOR}🌊〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰〰🌊")

    async def playerok_bot_start(self):
        # Устанавливаем время первого запуска только если его еще нет
        if self.stats.bot_launch_time is None:
            self.stats.bot_launch_time = datetime.now()
            set_stats(self.stats)  # Сохраняем время первого запуска

        def refresh_loop():
            last_api_key = self.config["playerok"]["api"].get("api_key", "")
            last_token = self.config["playerok"]["api"]["token"]
            last_cookies = self.config["playerok"]["api"].get("cookies", "")
            last_proxy = self.config["playerok"]["api"]["proxy"]
            last_ua = self.config["playerok"]["api"]["user_agent"]
            last_incident_active = None

            self.logger.info(f'Реврешер запущен!')

            def _safe_int(value, default=0):
                try:
                    return int(value)
                except Exception:
                    return default

            def _health_circles(level: int) -> str:
                normalized = max(1, min(5, _safe_int(level, 5)))
                if normalized >= 5:
                    filled = "\U0001F7E2"  # green
                elif normalized >= 3:
                    filled = "\U0001F7E0"  # orange
                else:
                    filled = "\U0001F534"  # red
                return (filled * normalized) + ("\u26AA" * (5 - normalized))

            def _read_health_snapshot() -> dict:
                try:
                    health = get_playerok_connection_health()
                    if isinstance(health, dict):
                        return health
                except Exception as e:
                    self.logger.debug(f"Не удалось прочитать health-снимок Playerok: {e}")
                return {
                    "window_minutes": 10,
                    "errors_10m": 0,
                    "fatal_streak": 0,
                    "incident_active": False,
                    "level": 5,
                    "circles": _health_circles(5),
                }

            async def _notify_signed_users(text: str) -> None:
                tg_bot = get_telegram_bot()
                if tg_bot is None or not getattr(tg_bot, "bot", None):
                    return

                signed_users = self.config.get("telegram", {}).get("bot", {}).get("signed_users", [])
                if not isinstance(signed_users, list):
                    return

                for user_id in signed_users:
                    try:
                        await tg_bot.bot.send_message(
                            chat_id=user_id,
                            text=text,
                            parse_mode="HTML",
                        )
                    except Exception as e:
                        self.logger.warning(f"Не удалось отправить health-уведомление пользователю {user_id}: {e}")

            def _schedule_signed_users_notification(text: str) -> None:
                loop_obj = get_telegram_bot_loop()
                if loop_obj is None:
                    self.logger.debug("Telegram loop недоступен: пропускаю health-уведомление")
                    return
                try:
                    asyncio.run_coroutine_threadsafe(_notify_signed_users(text), loop_obj)
                except Exception as e:
                    self.logger.error(f"Ошибка при постановке health-уведомления: {e}")

            while True:
                try:
                    acc_balance = getattr(getattr(self.account, "profile", None), "balance", None)
                    balance = getattr(acc_balance, "value", None)
                    if balance is None:
                        balance = "?"

                    username = self.account.username if self.account else "Не подключен"
                    set_title(f"Seal Playerok Bot v{VERSION} | {username}: {balance}₽")

                    new_config = sett.get("config")
                    if new_config and new_config != self.config:
                        self.config = new_config

                        api_cfg = self.config["playerok"]["api"]
                        current_api_key = api_cfg.get("api_key", "")
                        current_token = api_cfg.get("token", "")
                        current_cookies = api_cfg.get("cookies", "")
                        current_proxy = api_cfg.get("proxy", "")
                        current_ua = api_cfg.get("user_agent", "")

                        with self._cookies_save_lock:
                            self_saved_cookies = self._cookies_base

                        is_self_cookie_refresh = (
                            self_saved_cookies is not None
                            and current_cookies == self_saved_cookies
                        )
                        if is_self_cookie_refresh:
                            last_cookies = current_cookies
                            last_token = current_token

                        api_key_changed = current_api_key != last_api_key
                        token_changed = current_token != last_token
                        cookies_changed = current_cookies != last_cookies
                        proxy_changed = current_proxy != last_proxy
                        ua_changed = current_ua != last_ua

                        if api_key_changed or token_changed or cookies_changed or proxy_changed or ua_changed:
                            self.logger.info(f"{Fore.CYAN}🔄 Обнаружены изменения настроек, переподключаемся...")

                            success, msg = self.reconnect()

                            try:
                                tg_bot = get_telegram_bot()
                                if tg_bot:
                                    emoji = "✅" if success else "❌"
                                    asyncio.run_coroutine_threadsafe(
                                        tg_bot.log_event(
                                            text=log_text(
                                                title=f"{emoji} Переподключение к Playerok",
                                                text=esc(msg),
                                            )
                                        ),
                                        get_telegram_bot_loop()
                                    )
                            except Exception as e:
                                self.logger.error(f"Ошибка отправки уведомления: {e}")

                            refreshed_api = self.config["playerok"]["api"]
                            last_api_key = refreshed_api.get("api_key", "")
                            last_token = refreshed_api.get("token", "")
                            last_cookies = refreshed_api.get("cookies", "")
                            last_proxy = refreshed_api.get("proxy", "")
                            last_ua = refreshed_api.get("user_agent", "")

                    self._maybe_remind_api_key_migration()

                    if sett.get("messages") != self.messages:
                        self.messages = sett.get("messages")
                    if sett.get("custom_commands") != self.custom_commands:
                        self.custom_commands = sett.get("custom_commands")
                    new_auto_deliveries = normalize_auto_deliveries(sett.get("auto_deliveries") or [])
                    if new_auto_deliveries != self.auto_deliveries:
                        self.auto_deliveries = new_auto_deliveries
                    if sett.get("auto_restore_items") != self.auto_restore_items:
                        self.auto_restore_items = sett.get("auto_restore_items")
                    if sett.get("auto_raise_items") != self.auto_raise_items:
                        self.auto_raise_items = sett.get("auto_raise_items")
                    if sett.get("auto_complete_items") != self.auto_complete_items:
                        self.auto_complete_items = sett.get("auto_complete_items")

                    health = _read_health_snapshot()
                    incident_active = bool(health.get("incident_active"))
                    if last_incident_active is None:
                        last_incident_active = incident_active
                    elif not last_incident_active and incident_active:
                        level = max(1, min(5, _safe_int(health.get("level"), 1)))
                        circles = str(health.get("circles") or _health_circles(level))
                        errors_10m = max(0, _safe_int(health.get("errors_10m"), 0))
                        fatal_streak = max(0, _safe_int(health.get("fatal_streak"), 0))
                        window_minutes = max(1, _safe_int(health.get("window_minutes"), 10))

                        alert_text = (
                            "⚠️ <b>Проблемы с подключением к Playerok</b>\n\n"
                            "Бот фиксирует серию фатальных ошибок запросов.\n"
                            "Возможны проблемы на стороне Playerok или с вашим API-ключом/токеном/прокси.\n\n"
                            f"<b>Стабильность за {window_minutes} минут:</b> {escape(circles)} <b>{level}/5</b>\n"
                            f"<b>Ошибки:</b> {errors_10m}\n"
                            f"<b>Фатальный стрик:</b> {fatal_streak}"
                        )
                        _schedule_signed_users_notification(alert_text)
                        last_incident_active = True
                    elif last_incident_active and not incident_active:
                        level = max(1, min(5, _safe_int(health.get("level"), 5)))
                        circles = str(health.get("circles") or _health_circles(level))
                        errors_10m = max(0, _safe_int(health.get("errors_10m"), 0))
                        fatal_streak = max(0, _safe_int(health.get("fatal_streak"), 0))
                        window_minutes = max(1, _safe_int(health.get("window_minutes"), 10))

                        alert_text = (
                            "✅ <b>Подключение к Playerok восстановилось</b>\n\n"
                            "Серия фатальных ошибок прервалась, запросы снова проходят.\n\n"
                            f"<b>Стабильность за {window_minutes} минут:</b> {escape(circles)} <b>{level}/5</b>\n"
                            f"<b>Ошибки:</b> {errors_10m}\n"
                            f"<b>Фатальный стрик:</b> {fatal_streak}"
                        )
                        _schedule_signed_users_notification(alert_text)
                        last_incident_active = False
                except Exception as e:
                    # без этого одно исключение навсегда останавливает подхват настроек
                    self.logger.error(f"Ошибка в цикле обновления настроек: {e}", exc_info=True)

                time.sleep(5)

        def refresh_account_loop():
            while True:
                time.sleep(900)
                try:
                    self.refresh_account()
                except plapi_exceptions.UnauthorizedError:
                    acc = self.account
                    has_active_refresh = (
                        acc is not None
                        and not getattr(acc, "api_key", None)
                        and bool(acc._refresh_token())
                        and getattr(acc, "_refresh_blocked_until", 0.0) != float("inf")
                    )
                    if not has_active_refresh:
                        self._on_playerok_session_ended()
                    else:
                        self.logger.warning(
                            "⚠️ Не удалось обновить данные аккаунта (временная ошибка авторизации — "
                            "ждём автоматического продления сессии)"
                        )
                except Exception as e:
                    self.logger.warning(f"Не удалось обновить данные аккаунта: {safe_error(e)}")

        def check_banned_loop():
            while True:
                self.check_banned()
                time.sleep(900)

        def restore_expired_items_loop():
            while True:
                try:
                    auto_restore_cfg = self.config.get("playerok", {}).get("auto_restore_items", {})
                    if bool(auto_restore_cfg.get("expired", False)):
                        self.restore_expired_items()
                except Exception as e:
                    self.logger.error(f"{Fore.LIGHTRED_EX}Ошибка в цикле восстановления истёкших предметов: {Fore.WHITE}{e}")

                time.sleep(45)

        Thread(target=refresh_loop, daemon=True).start()
        Thread(target=refresh_account_loop, daemon=True).start()
        Thread(target=check_banned_loop, daemon=True).start()
        Thread(target=restore_expired_items_loop, daemon=True).start()


    async def _on_new_message(self, event: NewMessageEvent):
        if not self.is_connected or self.account is None:
            return
        if not event.message.user or not event.message.user.username:
            return
        self.log_new_message(event.message, event.chat)
        if event.message.user.id == self.account.id:
            return

        msg_text = event.message.text if event.message.text else ""
        user_role = getattr(event.message.user, "role", None)
        staff_role_label = {
            UserTypes.POSTMODERATOR: "👮 Постмодератор",
            UserTypes.SECURITY: "🛡 Служба безопасности",
            UserTypes.MODERATOR: "👮 Модератор",
        }.get(user_role)

        tg_logging_events = self.config["playerok"]["tg_logging"].get("events", {})
        if (
            self.config["playerok"]["tg_logging"]["enabled"]
            and (tg_logging_events.get("new_user_message", True)
            or tg_logging_events.get("new_system_message", True))
        ):
            do = False
            is_system_user = (
                event.message.user.username in ["Playerok.com", "Поддержка"]
                or staff_role_label is not None
            )

            if tg_logging_events.get("new_user_message", True) and not is_system_user:
                do = True
            if tg_logging_events.get("new_system_message", True) and is_system_user:
                do = True


            if do:
                # Проверяем, является ли сообщение системным (оплата, подтверждение и т.д.)
                emoji, formatted_msg = format_system_message(msg_text, event.message.deal)

                if formatted_msg:
                    # Системное сообщение о событии (оплата, подтверждение и т.д.)
                    title_emoji = emoji
                    text = formatted_msg
                else:
                    # Обычное сообщение или сообщение поддержки / администрации
                    if user_role is UserTypes.SECURITY:
                        title_emoji = "🛡"
                        user_emoji = "🛡"
                    elif user_role in (UserTypes.POSTMODERATOR, UserTypes.MODERATOR):
                        title_emoji = "👮"
                        user_emoji = "👮"
                    else:
                        title_emoji = "🆘" if is_system_user else "💌"
                        user_emoji = "🆘" if is_system_user else "👤"
                    role_suffix = f" <i>({staff_role_label})</i>" if staff_role_label else ""
                    text = f"{user_emoji} <b>{esc(event.message.user.username)}</b>{role_suffix}<b>:</b> "
                    text += esc(msg_text)
                    if event.message.file:
                        file_url = esc(event.message.file.url)
                        file_name = esc(event.message.file.filename or "файл")
                        text += f'<b><a href="{file_url}">{file_name}</a></b>'

                if event.message.images:
                    for ix, image in enumerate(event.message.images.image_list):
                        text += f'\n<a href="{esc(image.url)}">Приложенное фото {ix+1}</a>'

                asyncio.run_coroutine_threadsafe(
                    get_telegram_bot().log_event(
                        text=log_text(
                            title=f'{title_emoji} Новое сообщение в <a href="https://playerok.com/chats/{esc(event.chat.id)}">чате</a>',
                            text=text.strip()
                        ),
                        kb=log_new_mess_kb(event.message.user.username, event.chat.id)
                    ),
                    get_telegram_bot_loop()
                )


        if event.chat.id not in [self.account.system_chat_id, self.account.support_chat_id]:
            # миграция в new deal обработчик
            # if self._should_send_greeting(event.chat.id, event.message.id):
            #     greeting_msg = self.msg("first_message", username=event.message.user.username)
            #     if greeting_msg:
            #         self.send_message(event.chat.id, greeting_msg)


            if msg_text.lower() in ["!продавец", "!seller"]:
                asyncio.run_coroutine_threadsafe(
                    get_telegram_bot().call_seller(event.message.user.username, event.chat.id),
                    get_telegram_bot_loop()
                )
                self.send_message(event.chat.id, self.msg("cmd_seller"))

            # todo мб сделать возможность регистрации плагинами своих команд
            elif (
                    msg_text.lower() in ["!команды", "!commands"]
                    and self.config["playerok"]["custom_commands"]["enabled"]
            ):
                commands = [command for command in self.custom_commands.keys()]
                commands_row = '!продавец\n' + '\n'.join(commands)
                text = f'⌨️ Список доступных команд:\n<b>{commands_row}</b>'
                self.send_message(event.chat.id, text)

            elif msg_text.lower() in ["!умилялка", "#хочу умиляться"]:
                cute_png_path = get_random_cute_png_path()
                 
                if cute_png_path:
                    cute_text = "🥰🦭 Высылаю милую фоточку!\nУмиляемся на скорость!!!"
                    self.send_message(event.chat.id, cute_text)
                    await asyncio.sleep(2)
                    self.send_message(event.chat.id, photo_file_path=cute_png_path)
                else:
                    cute_text = "Админ не настроил умилялки("
                    self.send_message(event.chat.id, cute_text)

            elif self.config["playerok"]["custom_commands"]["enabled"]:
                command_answer = None
                commands_keys = [key for key in self.custom_commands.keys()]
                for msg_part in msg_text.split():
                    for command_key in commands_keys:
                        if msg_part == command_key or msg_part.lower() == command_key.lower():
                            command_answer = self.custom_commands[command_key]

                if command_answer:
                    if isinstance(command_answer, str):
                        command_answer = [command_answer]
                    msg = format_template(
                        "\n".join(str(line) for line in command_answer),
                        username=event.message.user.username,
                        chat_id=event.chat.id,
                    )
                    self.send_message(event.chat.id, msg)

                    # Отправка уведомления о получении команды
                    if (
                        self.config["playerok"]["tg_logging"]["enabled"]
                        and self.config["playerok"]["tg_logging"]["events"].get("command_received", True)
                    ):
                        asyncio.run_coroutine_threadsafe(
                            get_telegram_bot().log_event(
                                text=log_text(
                                    title=f'⌨️ Получена команда в <a href="https://playerok.com/chats/{esc(event.chat.id)}">чате</a>',
                                    text=f"<b>🤖 Команда:</b> {esc(msg_text)}\n"
                                         f"<b>👤 Пользователь:</b> {esc(event.message.user.username)}"
                                )
                            ),
                            get_telegram_bot_loop()
                        )


    async def _on_new_problem(self, event: DealHasProblemEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        self.log_new_problem(event.deal)
        if (
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("new_problem", True)
        ):
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="🤬 Новая жалоба в сделке",
                        text=f"{self._format_deal_line(event.deal.id)}\n"
                             f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                             f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                             f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                    ),
                    kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                ),
                get_telegram_bot_loop()
            )

        self.send_auto_response(
            event.chat.id,
            "deal_has_problem",
            username=event.deal.user.username,
            chat_id=event.chat.id,
            deal_id=event.deal.id,
            deal_item_name=event.deal.item.name,
            deal_item_price=event.deal.item.price,
        )

    async def _on_deal_problem_resolved(self, event: DealProblemResolvedEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        self.log_problem_resolved(event.deal)
        if (
                self.config["playerok"]["tg_logging"]["enabled"]
                and self.config["playerok"]["tg_logging"].get("events", {}).get("new_problem", True)
        ):
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="🥰 Проблема в сделке разрешена",
                        text=f"{self._format_deal_line(event.deal.id)}\n"
                             f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                             f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                             f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                    ),
                    kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                ),
                get_telegram_bot_loop()
            )

        self.send_auto_response(
            event.chat.id,
            "deal_problem_resolved",
            username=event.deal.user.username,
            chat_id=event.chat.id,
            deal_id=event.deal.id,
            deal_item_name=event.deal.item.name,
            deal_item_price=event.deal.item.price,
        )

    def _auto_delivery_log_enabled(self) -> bool:
        return bool(
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("auto_delivery", True)
        )

    def _send_auto_delivery_log(self, title: str, text: str, kb: InlineKeyboardMarkup | None = None):
        try:
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(text=log_text(title=title, text=text), kb=kb),
                get_telegram_bot_loop()
            )
        except Exception as e:
            self.logger.error(f"Не удалось отправить лог авто-выдачи в Telegram: {e}")

    def _auto_delivery_images(self, delivery: dict) -> list[str]:
        """Картинки авто-выдачи, которые есть на диске (пропавшие файлы пропускаются с предупреждением)."""
        refs = delivery.get("images") or []
        lost = missing_refs(refs)
        if lost:
            keyphrases = ", ".join(delivery.get("keyphrases", [])) or "—"
            self.logger.warning(f"Авто-выдача «{keyphrases}»: не найдены файлы картинок {', '.join(lost)} — отправлю без них")
        return existing_image_paths(refs)

    def _run_auto_delivery(self, event: NewDealEvent) -> str:
        """
        Выполняет авто-выдачу для новой сделки.

        Возвращает статус:
        - ``"sent"`` — выдача успешно отправлена покупателю;
        - ``"failed"`` — правило сработало, но отправка не удалась (или пустое сообщение);
        - ``"out_of_stock"`` — в мультивыдаче закончились товары;
        - ``"not_matched"`` — ни одно включённое правило не подошло к товару.
        """
        latest_raw = sett.get("auto_deliveries")
        auto_deliveries = normalize_auto_deliveries(latest_raw if latest_raw is not None else self.auto_deliveries)
        self.auto_deliveries = auto_deliveries

        matches: list[tuple[int, str, dict]] = []
        for idx, auto_delivery in enumerate(auto_deliveries):
            if not auto_delivery.get("enabled", True):
                continue
            phrase = match_auto_delivery_keyphrase(event.deal.item.name, auto_delivery.get("keyphrases", []))
            if phrase:
                matches.append((idx, phrase, auto_delivery))

        if not matches:
            return "not_matched"

        multi_matches = [m for m in matches if m[2].get("kind") == AUTO_DELIVERY_KIND_MULTI]
        if len(multi_matches) > 1:
            self.logger.warning(
                f"Найдено {len(multi_matches)} пересекающихся включённых мультивыдач для товара «{event.deal.item.name}»"
            )
            if self._auto_delivery_log_enabled():
                phrases_list = ", ".join(esc(m[1]) for m in multi_matches)
                self._send_auto_delivery_log(
                    "⚠️ Конфликт правил мультивыдачи",
                    f"Товар <b>{esc(event.deal.item.name or '—')}</b> совпал сразу с несколькими "
                    f"активными мультивыдачами (<code>{phrases_list}</code>).\n"
                    "<i>Оставьте на один товар только одну включённую мультивыдачу.</i>",
                )
            with_stock = [m for m in multi_matches if m[2].get("items")]
            matched_delivery_index, matched_phrase, matched_delivery = (
                with_stock[0] if with_stock else multi_matches[0]
            )
        else:
            matched_delivery_index, matched_phrase, matched_delivery = matches[0]

        buyer_username = getattr(event.deal.user, "username", None)
        template_values = dict(
            username=buyer_username,
            chat_id=event.chat.id,
            deal_id=event.deal.id,
            deal_item_name=event.deal.item.name,
            deal_item_price=event.deal.item.price,
        )
        history_base = dict(
            deal_id=event.deal.id,
            chat_id=event.chat.id,
            buyer=buyer_username,
            item_name=event.deal.item.name,
            item_price=event.deal.item.price,
            keyphrase=matched_phrase,
        )
        deal_lines = (
            f"{self._format_deal_line(event.deal.id)}\n"
            f"{self._format_buyer_line(buyer_username)}\n"
            f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
        )

        if matched_delivery.get("kind") == AUTO_DELIVERY_KIND_MULTI:
            target_keyphrases = list(matched_delivery.get("keyphrases", []))
            pop_result: dict[str, Any] = {
                "issued_item": None,
                "remaining": 0,
                "delivery": matched_delivery,
            }

            def _pop_multi_item(current_raw):
                current_list = normalize_auto_deliveries(current_raw if current_raw is not None else [])
                target_idx = None
                if (
                    0 <= matched_delivery_index < len(current_list)
                    and current_list[matched_delivery_index].get("kind") == AUTO_DELIVERY_KIND_MULTI
                    and current_list[matched_delivery_index].get("keyphrases") == target_keyphrases
                ):
                    target_idx = matched_delivery_index
                else:
                    for i, entry in enumerate(current_list):
                        if (
                            entry.get("enabled", True)
                            and entry.get("kind") == AUTO_DELIVERY_KIND_MULTI
                            and match_auto_delivery_keyphrase(event.deal.item.name, entry.get("keyphrases", []))
                        ):
                            target_idx = i
                            break
                if target_idx is None:
                    return current_list
                entry = current_list[target_idx]
                pop_result["delivery"] = entry
                entry_items = entry.get("items", [])
                if not entry_items:
                    pop_result["issued_item"] = None
                    pop_result["remaining"] = 0
                    return current_list
                pop_result["issued_item"] = entry_items.pop(0)
                entry["issued_total"] = int(entry.get("issued_total", 0)) + 1
                entry["issued_current_batch"] = int(entry.get("issued_current_batch", 0)) + 1
                pop_result["remaining"] = len(entry_items)
                return current_list

            updated_deliveries = sett.edit("auto_deliveries", _pop_multi_item)
            self.auto_deliveries = normalize_auto_deliveries(updated_deliveries)
            issued_item = pop_result["issued_item"]
            remaining = pop_result["remaining"]
            matched_delivery = pop_result["delivery"]
            multi_image_refs = list(matched_delivery.get("images") or [])
            multi_format = str(matched_delivery.get("format") or "")

            if issued_item is None:
                out_of_stock_message = "❌ Товар закончился. Напишите продавцу в чат."
                self.send_message(event.chat.id, out_of_stock_message)
                self.logger.warning(f'Мультивыдача пуста для сделки {event.deal.id}')
                rec = add_delivery_record(
                    status=DELIVERY_STATUS_OUT_OF_STOCK, kind=AUTO_DELIVERY_KIND_MULTI,
                    message=out_of_stock_message, remaining=0,
                    images=multi_image_refs, delivery_format=multi_format, **history_base,
                )
                if self._auto_delivery_log_enabled():
                    self._send_auto_delivery_log(
                        "⚠️ Остаток мультивыдачи пуст",
                        deal_lines
                        + f"<b>🧩 Ключевая фраза:</b> {escape(str(matched_phrase or '—'))}\n"
                        + "<i>Сделка не подтверждена автоматически — нажмите «📦 Выдать вручную» ниже.</i>",
                        kb=log_delivery_failed_kb(
                            record_id=(rec or {}).get("id"),
                            deal_id=event.deal.id,
                            username=buyer_username,
                            chat_id=event.chat.id,
                            can_retry=False,
                        ),
                    )
                return "out_of_stock"

            delivery_text = render_multi_delivery(
                multi_format, issued_item, **template_values
            )
            sent = self.send_message(event.chat.id, delivery_text, images=self._auto_delivery_images(matched_delivery))
            status = DELIVERY_STATUS_SENT if sent is not None else DELIVERY_STATUS_FAILED
            rec = add_delivery_record(
                status=status, kind=AUTO_DELIVERY_KIND_MULTI, good=issued_item,
                message=delivery_text, remaining=remaining,
                images=multi_image_refs, delivery_format=multi_format, **history_base,
            )

            if sent is None:
                self.logger.error(f'Не удалось отправить товар мультивыдачи для {event.deal.id} — строка сохранена в истории выдач')
            else:
                self.logger.info(f'Выдал товар из мультивыдачи для {event.deal.id}')

            if self._auto_delivery_log_enabled():
                title = "🚀📦 Выдан товар из мультивыдачи" if sent is not None else "❌ Не удалось отправить товар мультивыдачи"
                extra = (
                    ""
                    if sent is not None
                    else "\n<i>Отправка не подтверждена — сделка не завершена автоматически. "
                         "Нажмите «🔁 Повторить выдачу» (с проверкой дублей) или «📦 Выдать вручную» ниже.</i>"
                )
                alert_kb = None if sent is not None else log_delivery_failed_kb(
                    record_id=(rec or {}).get("id"),
                    deal_id=event.deal.id,
                    username=buyer_username,
                    chat_id=event.chat.id,
                    can_retry=True,
                )
                self._send_auto_delivery_log(
                    title,
                    deal_lines
                    + f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽\n"
                    + f"<b>🧩 Ключевая фраза:</b> {escape(str(matched_phrase or '—'))}\n"
                    + f"<b>Выданная строка:</b> <tg-spoiler>{escape(issued_item)}</tg-spoiler>\n"
                    + f"<b>Осталось:</b> {escape(str(remaining))}"
                    + extra,
                    kb=alert_kb,
                )
                if remaining == 0:
                    self._send_auto_delivery_log(
                        "⚠️ Последний товар мультивыдачи выдан",
                        deal_lines
                        + f"<b>🧩 Ключевая фраза:</b> {escape(str(matched_phrase or '—'))}\n"
                        + "<b>Остаток:</b> 0",
                    )
            return "sent" if sent is not None else "failed"

        static_message = render_static_delivery(matched_delivery.get("message", []), **template_values)
        static_image_refs = list(matched_delivery.get("images") or [])
        static_images = self._auto_delivery_images(matched_delivery)
        if not static_message and not static_images:
            self.logger.warning(f'Сообщение авто-выдачи пустое — сделка {event.deal.id} осталась без выдачи')
            return "failed"

        sent = self.send_message(event.chat.id, static_message, images=static_images)
        status = DELIVERY_STATUS_SENT if sent is not None else DELIVERY_STATUS_FAILED
        rec = add_delivery_record(
            status=status, kind=AUTO_DELIVERY_KIND_STATIC,
            message=static_message or f"🖼 Только картинки ({len(static_images)} шт.)",
            images=static_image_refs, **history_base,
        )
        if sent is None:
            self.logger.error(f'Не удалось отправить сообщение авто-выдачи для {event.deal.id}')
        else:
            self.logger.info(f'Выдал товар из автовыдачи для {event.deal.id}')

        if self._auto_delivery_log_enabled():
            title = "🚀📦 Выдан товар из автовыдачи" if sent is not None else "❌ Не удалось отправить авто-выдачу"
            extra = (
                ""
                if sent is not None
                else "\n<i>Отправка не подтверждена — сделка не завершена автоматически. "
                     "Нажмите «🔁 Повторить выдачу» или «📦 Выдать вручную» ниже.</i>"
            )
            alert_kb = None if sent is not None else log_delivery_failed_kb(
                record_id=(rec or {}).get("id"),
                deal_id=event.deal.id,
                username=buyer_username,
                chat_id=event.chat.id,
                can_retry=True,
            )
            self._send_auto_delivery_log(
                title,
                deal_lines
                + f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽\n"
                + f"<b>🧩 Ключевая фраза:</b> {escape(str(matched_phrase or '—'))}"
                + extra,
                kb=alert_kb,
            )
        return "sent" if sent is not None else "failed"

    def retry_delivery_record(self, record_id: int) -> dict[str, Any]:
        """
        Довыдача в 1 клик по записи из истории авто-выдач.
        Перед повторной отправкой сверяет историю чата, чтобы не отправить дубль.
        """
        record = get_delivery_record(record_id)
        if not record:
            return {"ok": False, "error": f"Запись выдачи #{record_id} не найдена в истории."}
        if record.get("status") == DELIVERY_STATUS_SENT:
            return {"ok": True, "already_sent": True, "already_in_chat": False, "record": record}
        if not self.is_connected or self.account is None:
            return {"ok": False, "error": "Нет подключения к аккаунту Playerok."}

        chat_id = str(record.get("chat_id") or "").strip()
        if not chat_id:
            return {"ok": False, "error": "В записи отсутствует chat_id покупателя."}

        raw_msg = str(record.get("message") or "")
        image_refs = list(record.get("images") or [])
        image_paths = existing_image_paths(image_refs) if image_refs else []
        send_text: str | None = raw_msg.strip() or None
        if send_text and send_text.startswith("🖼 Только картинки") and image_paths:
            send_text = None
        if not send_text and not image_paths:
            return {"ok": False, "error": "В записи нет текста или картинок для повторной отправки."}

        # Проверяем историю чата с запасом SENT_LOOKBACK, чтобы не задублировать уже дошедшее сообщение
        if send_text:
            since_ts = time.time() - 3600
            raw_time = record.get("time")
            if raw_time:
                try:
                    since_ts = datetime.fromisoformat(str(raw_time)).timestamp() - SENT_LOOKBACK
                except Exception:
                    pass
            existing = self._find_sent_message(chat_id, send_text, since_ts=since_ts)
            if existing is not None:
                updated = update_delivery_record(
                    record_id,
                    status=DELIVERY_STATUS_SENT,
                    retried_at=datetime.now().isoformat(timespec="seconds"),
                    retried_manual=False,
                    already_in_chat=True,
                ) or dict(record, status=DELIVERY_STATUS_SENT)
                self.logger.info(
                    f"🔁 Довыдача #{record_id} (сделка {record.get('deal_id')}): сообщение уже есть в чате — дубль пропущен"
                )
                return {"ok": True, "already_sent": False, "already_in_chat": True, "record": updated}

        sent = self.send_message(chat_id, send_text, images=image_paths or None)
        if sent is None:
            return {"ok": False, "error": "Playerok не принял сообщение — проверьте соединение и попробуйте ещё раз."}

        updated = update_delivery_record(
            record_id,
            status=DELIVERY_STATUS_SENT,
            retried_at=datetime.now().isoformat(timespec="seconds"),
            retried_manual=False,
            already_in_chat=False,
        ) or dict(record, status=DELIVERY_STATUS_SENT)
        self.logger.info(f"🔁 Довыдача #{record_id} (сделка {record.get('deal_id')}) успешно отправлена покупателю")
        return {"ok": True, "already_sent": False, "already_in_chat": False, "record": updated}

    def manual_deliver_for_record(self, record_id: int, raw_input: str) -> dict[str, Any]:
        """
        Ручная довыдача из Telegram по записи истории (при сбое или пустом складе мультивыдачи).
        Если у мультивыдачи сохранён шаблон `delivery_format`, подставляет строку в него.
        """
        record = get_delivery_record(record_id)
        if not record:
            return {"ok": False, "error": f"Запись выдачи #{record_id} не найдена в истории."}
        if not self.is_connected or self.account is None:
            return {"ok": False, "error": "Нет подключения к аккаунту Playerok."}

        chat_id = str(record.get("chat_id") or "").strip()
        if not chat_id:
            return {"ok": False, "error": "В записи отсутствует chat_id покупателя."}

        cleaned = str(raw_input or "").strip()
        if not cleaned:
            return {"ok": False, "error": "Пустой текст выдачи."}

        is_multi = record.get("kind") == AUTO_DELIVERY_KIND_MULTI
        delivery_format = str(record.get("delivery_format") or "").strip()
        if is_multi and delivery_format:
            rendered_text = render_multi_delivery(
                delivery_format,
                cleaned,
                username=record.get("buyer"),
                chat_id=chat_id,
                deal_id=record.get("deal_id"),
                deal_item_name=record.get("item_name"),
                deal_item_price=record.get("item_price"),
            )
        else:
            rendered_text = cleaned

        image_refs = list(record.get("images") or [])
        image_paths = existing_image_paths(image_refs) if image_refs else []
        sent = self.send_message(chat_id, rendered_text, images=image_paths or None)
        if sent is None:
            return {"ok": False, "error": "Playerok не принял сообщение — проверьте соединение и попробуйте ещё раз."}

        updates: dict[str, Any] = {
            "status": DELIVERY_STATUS_SENT,
            "message": rendered_text,
            "retried_at": datetime.now().isoformat(timespec="seconds"),
            "retried_manual": True,
            "already_in_chat": False,
        }
        if is_multi:
            updates["good"] = cleaned
        updated = update_delivery_record(record_id, **updates) or dict(record, **updates)
        self.logger.info(f"📦 Ручная довыдача #{record_id} (сделка {record.get('deal_id')}) отправлена покупателю")
        return {"ok": True, "record": updated, "sent_text": rendered_text}

    async def _on_new_deal(self, event: NewDealEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        self.log_new_deal(event.deal)
        self._record_new_deal_async(event.deal)
        if (
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("new_deal", True)
        ):
            try:
                tg_bot = get_telegram_bot()
                tg_loop = get_telegram_bot_loop()

                if not tg_bot:
                    self.logger.error("Не удалось получить экземпляр Telegram бота для отправки уведомления")
                elif not tg_loop:
                    self.logger.error("Не удалось получить event loop Telegram бота для отправки уведомления")
                else:
                    self.logger.info(f"Отправка уведомления о новой сделке {event.deal.id} в Telegram")
                    asyncio.run_coroutine_threadsafe(
                        tg_bot.log_event(
                            text=log_text(
                                title="📋 Новая сделка",
                                text=f"{self._format_deal_line(event.deal.id)}\n"
                                     f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                                     f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                                     f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                            ),
                            kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                        ),
                        tg_loop
                    )
            except Exception as e:
                self.logger.error(f"Ошибка при попытке отправить уведомление о новой сделке: {e}")

        # Проверяем, нужно ли отправить приветственное сообщение (по истории чата)
        if self._should_send_greeting_with_deal(event.chat.id, event):
            greeting_sent = self.send_auto_response(
                event.chat.id,
                "first_message",
                username=event.deal.user.username,
                chat_id=event.chat.id,
                deal_id=event.deal.id,
                deal_item_name=event.deal.item.name,
                deal_item_price=event.deal.item.price,
            )
            if greeting_sent:  # Отправляем только если сообщение включено
                self.logger.info(f'Отправил приветственное сообщение для {event.deal.user.username}')

        delivery_status = "not_matched"
        if self.config["playerok"]["auto_deliveries"]["enabled"]:
            try:
                delivery_status = self._run_auto_delivery(event) or "not_matched"
            except Exception as e:
                delivery_status = "failed"
                self.logger.error(f"Ошибка авто-выдачи для сделки {event.deal.id}: {safe_error(e)}", exc_info=True)
        if self._should_auto_complete_deal(event.deal):
            if delivery_status in ("sent", "not_matched"):
                deal_id = str(getattr(event.deal, "id", "unknown"))
                self._start_daemon_thread(
                    self._auto_complete_deal_worker,
                    args=(event.deal,),
                    name=f"auto-complete-deal-{deal_id}",
                )
            else:
                self.logger.warning(
                    f"{Fore.YELLOW}Автоподтверждение сделки {event.deal.id} пропущено: "
                    f"авто-выдача завершилась со статусом «{delivery_status}»"
                )

    async def _on_item_paid(self, event: ItemPaidEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return
        elif not self.config["playerok"]["auto_restore_items"]["enabled"]:
            return

        if self._is_item_in_restore_scope(event.deal.item.name):
            self._enqueue_after_sale_restore(event.deal.item)

    async def _on_item_sent(self, event: ItemSentEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        first_message_config = self.messages.get("deal_sent", {})
        if first_message_config.get("enabled", True):
            if self.send_auto_response(event.chat.id, "deal_sent", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name,
                                       deal_item_price=event.deal.item.price):
                self.logger.info('Отправил сообщение после нашего подтверждения')
        # возьми телефон детка я знаю ты хочешь позвонить
        # if (
        #     self.config["playerok"]["tg_logging"]["enabled"]
        #     and self.config["playerok"]["tg_logging"].get("events", {}).get("deal_status_changed", True)
        # ):
        #     asyncio.run_coroutine_threadsafe(
        #         get_telegram_bot().log_event(
        #             text=log_text(
        #                 title=f'✅ Мы подтвердили заказ <a href="https://playerok.com/deal/{event.deal.id}/">сделки #{event.deal.id}</a>',
        #                 text=f"<b>👤 Покупатель:</b> {event.deal.user.username}\n"
        #                      f"<b>📦 Товар:</b> {event.deal.item.name}\n"
        #                      f"<b>💰 Сумма:</b> {event.deal.item.price or '?'}₽"
        #             ),
        #             kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
        #         ),
        #         get_telegram_bot_loop()
        #     )

        try:
            auto_reminder_config = self.config.get("playerok", {}).get("auto_reminder", {})
            if auto_reminder_config.get("enabled", False):
                add_deal_to_auto_reminder(event.deal, event.chat.id)
        except Exception as e:
            self.logger.error(f"Не удалось добавить сделку {event.deal.id} в авто-напоминания: {e}")


    async def _on_deal_confirmed(self, event: DealConfirmedEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        remove_deal_from_auto_reminder(event.deal.id)

        self.log_deal_confirm(event.deal)
        if (
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("deal_status_changed", True)
        ):
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="✅ Покупатель подтвердил сделку",
                        text=f"{self._format_deal_line(event.deal.id)}\n"
                             f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                             f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                             f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                    ),
                    kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                ),
                get_telegram_bot_loop()
            )

        self.send_auto_response(event.chat.id, "deal_confirmed", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name,
                                deal_item_price=event.deal.item.price)

    async def _on_deal_rolled_back(self, event: DealConfirmedEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        remove_deal_from_auto_reminder(event.deal.id)

        self.log_deal_rolled_back(event.deal)
        if (
                self.config["playerok"]["tg_logging"]["enabled"]
                and self.config["playerok"]["tg_logging"].get("events", {}).get("deal_status_changed", True)
        ):
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="❌ Произошёл возврат по сделке",
                        text=f"{self._format_deal_line(event.deal.id)}\n"
                             f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                             f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                             f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                    ),
                    kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                ),
                get_telegram_bot_loop()
            )

        self.send_auto_response(event.chat.id, "deal_refunded", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name,
                                deal_item_price=event.deal.item.price)
        self._record_refund_async(event.deal)


    async def _on_deal_confirmed_automatically(self, event: DealConfirmedEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        remove_deal_from_auto_reminder(event.deal.id)

        self.log_deal_confirm(event.deal)
        if (
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("deal_status_changed", True)
        ):
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="⌛ Система подтвердила сделку за покупателя",
                        text=f"{self._format_deal_line(event.deal.id)}\n"
                             f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                             f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                             f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                    ),
                    kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                ),
                get_telegram_bot_loop()
            )

        self.send_auto_response(event.chat.id, "deal_confirmed", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name,
                                deal_item_price=event.deal.item.price)

    async def _on_new_review(self, event: NewReviewEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        await self.send_new_review_notification(event.deal, event.chat.id)

        self.send_auto_response(
            event.chat.id,
            "new_review_response",
            username=event.deal.user.username,
            chat_id=event.chat.id,
            deal_id=event.deal.id,
            deal_item_name=event.deal.item.name,
            deal_item_price=event.deal.item.price,
        )

        self._record_review_async(event.deal)


    #old handler
    async def _on_deal_status_changed(self, event: DealStatusChangedEvent):
        if not self.is_connected or self.account is None:
            return
        if event.deal.user.id == self.account.id:
            return

        status_frmtd = "Неизвестный"
        if event.deal.status is ItemDealStatuses.PAID: status_frmtd = "Оплачен"
        elif event.deal.status is ItemDealStatuses.PENDING: status_frmtd = "В ожидании отправки"
        elif event.deal.status is ItemDealStatuses.SENT: status_frmtd = "Продавец подтвердил выполнение"
        elif event.deal.status is ItemDealStatuses.CONFIRMED: status_frmtd = "Покупатель подтвердил сделку"
        elif event.deal.status is ItemDealStatuses.ROLLED_BACK: status_frmtd = "Возврат"

        self.log_deal_status_changed(event.deal, status_frmtd)
        if (
            self.config["playerok"]["tg_logging"]["enabled"]
            and self.config["playerok"]["tg_logging"].get("events", {}).get("deal_status_changed", True)
        ):
            asyncio.run_coroutine_threadsafe(
                get_telegram_bot().log_event(
                    text=log_text(
                        title="📋 Статус сделки изменился",
                        text=f"{self._format_deal_line(event.deal.id)}\n"
                             f"{self._format_buyer_line(getattr(event.deal.user, 'username', None))}\n"
                             f"<b>🔄 Новый статус:</b> {escape(str(status_frmtd or '—'))}\n"
                             f"<b>📦 Товар:</b> {escape(str(event.deal.item.name or '—'))}\n"
                             f"<b>💰 Сумма:</b> {escape(str(event.deal.item.price or '?'))}₽"
                    ),
                    kb=log_new_deal_kb(event.deal.user.username, event.deal.id, event.chat.id)
                ),
                get_telegram_bot_loop()
            )

        # if event.deal.status is ItemDealStatuses.PENDING:
        #     self.send_message(event.chat.id, self.msg("deal_pending", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name, deal_item_price=event.deal.item.price))
        # if event.deal.status is ItemDealStatuses.SENT:
        #     self.send_message(event.chat.id, self.msg("deal_sent", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name, deal_item_price=event.deal.item.price))
        if event.deal.status is ItemDealStatuses.CONFIRMED:
            self.send_auto_response(event.chat.id, "deal_confirmed", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name, deal_item_price=event.deal.item.price)
        elif event.deal.status is ItemDealStatuses.ROLLED_BACK:
            self.send_auto_response(event.chat.id, "deal_refunded", username=event.deal.user.username, chat_id=event.chat.id, deal_id=event.deal.id, deal_item_name=event.deal.item.name, deal_item_price=event.deal.item.price)



    async def run_bot(self):
        started_in_recovery_mode = False
        playerok_api_ready = self._is_playerok_api_ready()

        if playerok_api_ready and (not self.is_connected or self.account is None or self.playerok_account is None):
            started_in_recovery_mode = True
            self.logger.warning(f"{Fore.YELLOW}⚠️ Playerok недоступен на старте.")
            api_key_configured = bool(str((self.config or {}).get("playerok", {}).get("api", {}).get("api_key") or "").strip())
            self._notify_startup_status(
                active=False,
                details=(
                    "🔑 Проверь API-ключ Playerok — переподключусь автоматически."
                    if api_key_configured
                    else "🔑 Проверь API-ключ (или cookies и User-Agent) — переподключусь автоматически."
                ),
            )

            try:
                mark_playerok_startup_fatal_incident()
            except Exception as e:
                self.logger.debug(f"Не удалось обновить health-флаг старта Playerok: {e}")

            try:
                tg_bot = get_telegram_bot()
                if tg_bot:
                    asyncio.run_coroutine_threadsafe(
                        tg_bot.log_event(
                            text=log_text(
                                title="⚠️ Playerok недоступен при старте",
                                text=(
                                    "Не удалось подключиться к Playerok при запуске.\n"
                                    "Telegram-бот уже запущен и продолжит попытки восстановления."
                                ),
                            )
                        ),
                        get_telegram_bot_loop(),
                    )
            except Exception:
                pass
        elif not playerok_api_ready:
            self._notify_startup_status(
                active=False,
                details="🔑 Отправь API-ключ Playerok (или cookies + User-Agent) в Telegram — и я оживлю аккаунт!",
            )
            self.logger.info(f"{Fore.YELLOW}⏳ Playerok ещё не активирован: ожидаю API-ключ (или cookies и User-Agent).")
        else:
            auth_badge = " <i>(API-ключ)</i>" if getattr(self.account, "api_key", None) else ""
            self._notify_startup_status(
                active=True,
                details=f"👤 <a href='https://playerok.com/profile/{quote(str(self.account.username), safe='')}'>{escape(str(self.account.username))}</a>{auth_badge} — погнали работать! 🚀",
            )
            self.logger.info(f"{SUCCESS_COLOR}✅ Аккаунт Playerok активен: {self.account.username}")

        if not getattr(self, "_event_handlers_registered", False):
            add_playerok_event_handler(EventTypes.NEW_MESSAGE, PlayerokBot._on_new_message, 0)
            add_playerok_event_handler(EventTypes.DEAL_HAS_PROBLEM, PlayerokBot._on_new_problem, 0)
            add_playerok_event_handler(EventTypes.NEW_DEAL, PlayerokBot._on_new_deal, 0)
            add_playerok_event_handler(EventTypes.NEW_REVIEW, PlayerokBot._on_new_review, 0)
            add_playerok_event_handler(EventTypes.ITEM_PAID, PlayerokBot._on_item_paid, 0)
            add_playerok_event_handler(EventTypes.DEAL_CONFIRMED, PlayerokBot._on_deal_confirmed, 0)
            add_playerok_event_handler(EventTypes.DEAL_ROLLED_BACK, PlayerokBot._on_deal_rolled_back, 0)
            add_playerok_event_handler(EventTypes.DEAL_PROBLEM_RESOLVED, PlayerokBot._on_deal_problem_resolved, 0)
            add_playerok_event_handler(EventTypes.ITEM_SENT, PlayerokBot._on_item_sent, 0)
            add_playerok_event_handler(EventTypes.DEAL_CONFIRMED_AUTOMATICALLY, PlayerokBot._on_deal_confirmed_automatically, 0)
            self._event_handlers_registered = True

        if playerok_api_ready:
            self._start_listener()
            if started_in_recovery_mode:
                self.logger.warning(f"{Fore.YELLOW}⚠️ Слушатель запущен в режиме восстановления.")
            else:
                self.logger.info(f"{SUCCESS_COLOR}✅ Слушатель событий запущен.")
        else:
            self.logger.info("ℹ️ Слушатель не запущен: Playerok пока не активирован.")

