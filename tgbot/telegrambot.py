from __future__ import annotations
import asyncio
import textwrap
import logging
import random
import threading
import sys
import time
import traceback
from html import escape as html_escape
from colorama import Fore
from aiogram import Bot, Dispatcher, F
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.types import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup
from aiogram.exceptions import TelegramRetryAfter, TelegramNetworkError, TelegramForbiddenError, TelegramAPIError
import re

from __init__ import ACCENT_COLOR, VERSION, DEVELOPER, REPOSITORY, TELEGRAM_CHANNEL, TELEGRAM_CHAT, TELEGRAM_BOT
from settings import Settings as sett
from core.proxy_utils import normalize_proxy, validate_proxy
from core import tg_connection as tgc
from core.plugins import get_plugins
from core.handlers import call_bot_event

from . import router as main_router
from . import templates as templ
from .cookie_guide import build_cookie_collection_instruction


logger = logging.getLogger("seal.telegram")

TG_PROXY_HELP_TEXT = (
    "Если Telegram недоступен напрямую (например, в RU регионе), подключите бесплатный "
    "Cloudflare Worker (telegram.api.custom_api_url) или прокси не RU региона (telegram.api.proxy) "
    "в bot_settings/config.json либо в меню бота: Настройки → 📡 Подключение к Telegram. "
    "Инструкция — в README, раздел «Подключение к Telegram». Прокси: https://proxylin.net?ref=448587"
)

# Сторож подключения
WATCHDOG_INTERVAL = 20           # как часто проверять состояние, сек
WATCHDOG_FAILS_TO_SWITCH = 7     # сколько неудачных запросов подряд считать сбоем
WATCHDOG_RETURN_INTERVAL = 600   # как часто пробовать вернуться на основной способ, сек

# Сторож цикла Telegram (отдельный поток): замечает, что бот перестал отвечать
LOOP_PROBE_INTERVAL = 5           # как часто проверять цикл, сек
LOOP_STALL_SECONDS = 30           # цикл не отвечает дольше — пишем в лог, где он завис
LOOP_STALL_REPEAT_SECONDS = 300   # повторный отчёт, пока зависание продолжается
POLLING_SILENCE_SECONDS = 300     # ни ответов Telegram, ни ошибок — поллинг стоит


def _build_tg_proxy_url(raw_proxy: str | None) -> tuple[str | None, str | None]:
    """
    Возвращает прокси для aiogram и нормализованное значение для config.
    """
    proxy = (raw_proxy or "").strip()
    if not proxy:
        return None, None

    validate_proxy(proxy)
    normalized_proxy = normalize_proxy(proxy)

    if normalized_proxy.startswith(("socks5://", "socks4://", "http://", "https://")):
        return normalized_proxy, normalized_proxy

    # По умолчанию для TG-прокси без схемы используем HTTP.
    return f"http://{normalized_proxy}", normalized_proxy


class TelegramFetchUpdatesHintHandler(logging.Handler):
    def emit(self, record: logging.LogRecord):
        try:
            message = record.getMessage()
        except Exception:
            return

        if "Failed to fetch updates" in message and "TelegramNetworkError" in message:
            logger.warning(TG_PROXY_HELP_TEXT)


def _hide_polling_backoff_notice(record: logging.LogRecord) -> bool:
    # «Sleep for … and try again» дублирует каждую ошибку «Failed to fetch updates»
    return not str(record.msg).startswith("Sleep for")


def get_telegram_bot() -> TelegramBot | None:
    if hasattr(TelegramBot, "instance"):
        return getattr(TelegramBot, "instance")


def get_telegram_bot_loop() -> asyncio.AbstractEventLoop | None:
    if hasattr(get_telegram_bot(), "loop"):
        return getattr(get_telegram_bot(), "loop")


class TelegramBot:
    def __new__(cls, *args, **kwargs) -> TelegramBot:
        if not hasattr(cls, "instance"):
            cls.instance = super(TelegramBot, cls).__new__(cls)
        return getattr(cls, "instance")

    def __init__(self):
        logging.getLogger("aiogram").setLevel(logging.ERROR)
        logging.getLogger("aiogram.event").setLevel(logging.ERROR)
        dispatcher_logger = logging.getLogger("aiogram.dispatcher")
        # INFO: в логе видно «Connection established» после сбоя и остановку поллинга
        dispatcher_logger.setLevel(logging.INFO)
        if _hide_polling_backoff_notice not in dispatcher_logger.filters:
            dispatcher_logger.addFilter(_hide_polling_backoff_notice)
        if not any(isinstance(handler, TelegramFetchUpdatesHintHandler) for handler in dispatcher_logger.handlers):
            dispatcher_logger.addHandler(TelegramFetchUpdatesHintHandler())

        config = sett.get("config")
        self.connection_tracker = tgc.ConnectionTracker()
        self.active_route: str = tgc.preferred_route(config)
        self._route_lock = asyncio.Lock()
        self._watchdog_task: asyncio.Task | None = None
        self._last_return_attempt: float = 0.0
        self.bot = self._build_bot_from_config(config)
        self.dp = Dispatcher()

        # Добавляем middleware для проверки авторизации и статуса плагинов
        from .middleware import AuthMiddleware, PluginStateMiddleware, ErrorMiddleware
        
        # ErrorMiddleware должен быть первым, чтобы перехватывать все ошибки
        self.dp.message.middleware(ErrorMiddleware())
        self.dp.callback_query.middleware(ErrorMiddleware())
        
        self.dp.message.middleware(PluginStateMiddleware())
        self.dp.callback_query.middleware(PluginStateMiddleware())
        self.dp.message.middleware(AuthMiddleware())
        self.dp.callback_query.middleware(AuthMiddleware())

        for plugin in get_plugins():
            try:
                logger.info(
                    f"Регистрация TG-роутеров плагина {plugin.meta.name}: {len(plugin.telegram_bot_routers)}"
                )
                for router in plugin.telegram_bot_routers:
                    main_router.include_router(router)
                # Помечаем, что роутеры уже зарегистрированы
                plugin._routers_registered = True
            except Exception as e:
                logger.error(f"✗ Ошибка при регистрации роутеров плагина {plugin.meta.name}: {e}")
                logger.info(f"Бот продолжит работу без роутеров плагина {plugin.meta.name}")
        self.dp.include_router(main_router)
        self._startup_status_message_ids: dict[int, int] = self._load_startup_status_message_ids()
        self._startup_status_last_text: dict[int, str] = {}
        self._startup_status_lock = asyncio.Lock()
        self._playerok_startup_active: bool = False
        self._playerok_startup_details: str = "Запускаюсь, проверяю Playerok…"
        self._playerok_activation_prompt_sent: bool = False
        self._recovery_dialog_lock = threading.Lock()
        self._active_recovery_dialog_users: set[int] = set()

    def _warn_broken_settings(self, config: dict) -> None:
        api_cfg = tgc.get_api_cfg(config)
        if str(api_cfg.get("proxy") or "").strip() and not tgc.is_route_configured(tgc.ROUTE_PROXY, config):
            logger.warning(
                "Некорректный TG-прокси в bot_settings/config.json (telegram.api.proxy) — он будет пропущен."
            )
        if str(api_cfg.get("custom_api_url") or "").strip() and not tgc.is_route_configured(tgc.ROUTE_WORKER, config):
            logger.warning(
                "Некорректный адрес воркера в bot_settings/config.json (telegram.api.custom_api_url) — он будет пропущен."
            )

    def _build_session_for_route(self, route: str, config: dict):
        try:
            return tgc.build_session(route, config, tracker=self.connection_tracker), route
        except Exception as e:
            logger.warning(
                f"Не удалось подготовить подключение к Telegram {tgc.describe_route(route, config)}: {e}. "
                f"Использую подключение напрямую."
            )
            return tgc.build_session(tgc.ROUTE_DIRECT, config, tracker=self.connection_tracker), tgc.ROUTE_DIRECT

    def _build_bot_from_config(self, config: dict | None = None, route: str | None = None) -> Bot:
        config = config or sett.get("config")
        token = config["telegram"]["api"]["token"]
        self._warn_broken_settings(config)
        route = route if route in tgc.ROUTES else tgc.preferred_route(config)
        session, route = self._build_session_for_route(route, config)
        self.active_route = route
        logger.info(f"Подключение к Telegram: {tgc.describe_route(route, config)}")
        return Bot(token=token, session=session)

    async def _apply_route(self, route: str, config: dict | None = None) -> None:
        """Переключает уже созданного бота на другой способ подключения без перезапуска."""
        config = config or sett.get("config")
        # Без тихого отката на «напрямую»: переключаемся только на тот способ, который проверили.
        new_session = tgc.build_session(route, config, tracker=self.connection_tracker)
        old_session = self.bot.session
        self.bot.session = new_session
        self.active_route = route
        self.connection_tracker.reset()
        try:
            await old_session.close()
        except Exception:
            pass

    def get_connection_status(self) -> dict:
        config = sett.get("config")
        preferred = tgc.preferred_route(config)
        return {
            "active": self.active_route,
            "preferred": preferred,
            "is_fallback": self.active_route != preferred,
            "failures": self.connection_tracker.consecutive_failures,
        }

    async def switch_route(self, route: str, *, make_preferred: bool = True,
                           probed: tgc.ProbeResult | None = None) -> tgc.ProbeResult:
        """
        Проверяет способ подключения и, если он работает, переключает на него бота.
        При make_preferred=True сохраняет способ как основной (telegram.api.mode).
        probed — свежий успешный результат проверки этого способа (повторно не проверяем).
        """
        config = sett.get("config")
        token = config["telegram"]["api"]["token"]
        if probed is not None and probed.ok and probed.route == route:
            result = probed
        else:
            result = await tgc.probe_route_with_retries(token, route, config, attempts=2)
        if not result.ok:
            return result
        async with self._route_lock:
            if make_preferred:
                config = sett.get("config")
                config["telegram"]["api"]["mode"] = route
                sett.set("config", config)
            await self._apply_route(route, config)
        logger.info(f"Подключение к Telegram переключено: {tgc.describe_route(route, config)}")
        return result

    async def _notify_route_change(self, text: str) -> None:
        config = sett.get("config")
        for user_id in self._get_unique_signed_user_ids(config):
            try:
                await self.bot.send_message(chat_id=user_id, text=text, parse_mode="HTML")
            except Exception as e:
                logger.debug(f"Не удалось уведомить о смене подключения user_id={user_id}: {e}")

    async def _watchdog_tick(self) -> None:
        """Одна проверка сторожа: при сбое ищет рабочий способ, на запасном — пробует вернуться."""
        import time as _time

        config = sett.get("config")
        api_cfg = tgc.get_api_cfg(config)
        if not api_cfg.get("auto_fallback", True):
            return
        token = api_cfg.get("token")
        preferred = tgc.preferred_route(config)

        if self.connection_tracker.consecutive_failures >= WATCHDOG_FAILS_TO_SWITCH:
            chain = tgc.route_chain(config, preferred)
            if len(chain) < 2 and self.active_route == preferred:
                return  # переключаться некуда
            logger.warning(
                f"Telegram не отвечает {tgc.describe_route(self.active_route, config)} "
                f"({self.connection_tracker.consecutive_failures} ошибок подряд). Ищу рабочий способ: "
                + " → ".join(tgc.ROUTE_TITLES[r] for r in chain)
            )
            found, results = await tgc.find_working_route(
                token, config, preferred=preferred, preferred_attempts=2
            )
            if not found:
                logger.error(
                    "Ни один способ подключения к Telegram не работает: "
                    + "; ".join(f"{tgc.ROUTE_TITLES[r.route]} — {tgc.describe_reason(r.reason)}" for r in results)
                )
                logger.warning(TG_PROXY_HELP_TEXT)
                self.connection_tracker.reset()
                return
            if found.route == self.active_route:
                self.connection_tracker.reset()
                return
            async with self._route_lock:
                previous = self.active_route
                await self._apply_route(found.route, config)
            self._last_return_attempt = _time.monotonic()
            logger.warning(
                f"Подключение к Telegram переключено: {tgc.ROUTE_TITLES[previous]} → "
                f"{tgc.describe_route(found.route, config)}"
            )
            if found.route == preferred:
                text = (
                    f"✅ <b>Подключение к Telegram восстановлено</b>\n\n"
                    f"Снова работаю {html_escape(tgc.describe_route(found.route, config))}."
                )
            else:
                text = (
                    f"⚠️ <b>Основной способ подключения к Telegram не отвечает</b>\n\n"
                    f"Было: {html_escape(tgc.ROUTE_TITLES[previous])}\n"
                    f"Сейчас: {html_escape(tgc.describe_route(found.route, config))} (запасной)\n\n"
                    f"Каждые {WATCHDOG_RETURN_INTERVAL // 60} мин. проверяю основной способ и вернусь на него, "
                    f"когда он заработает. Настройки: ⚙️ Настройки → 📡 Подключение к Telegram."
                )
            await self._notify_route_change(text)
            return

        if self.active_route != preferred:
            now = _time.monotonic()
            if now - self._last_return_attempt < WATCHDOG_RETURN_INTERVAL:
                return
            self._last_return_attempt = now
            result = await tgc.probe_route(token, preferred, config)
            if not result.ok:
                logger.info(
                    f"Основной способ подключения ({tgc.ROUTE_TITLES[preferred]}) пока не работает, "
                    f"остаюсь {tgc.ROUTE_TITLES[self.active_route]}."
                )
                return
            async with self._route_lock:
                previous = self.active_route
                await self._apply_route(preferred, config)
            logger.info(
                f"Основной способ подключения к Telegram снова работает: {tgc.ROUTE_TITLES[previous]} → "
                f"{tgc.describe_route(preferred, config)}"
            )
            await self._notify_route_change(
                f"✅ <b>Основной способ подключения к Telegram снова работает</b>\n\n"
                f"Вернулся: {html_escape(tgc.describe_route(preferred, config))}."
            )

    async def _connection_watchdog(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            try:
                await self._watchdog_tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.debug(f"Сторож подключения к Telegram: {e}")

    def _start_loop_watchdog(self) -> None:
        """Запускает сторож цикла Telegram в отдельном потоке (один раз на процесс)."""
        self._loop_thread_id = threading.get_ident()
        self._loop_heartbeat = time.monotonic()
        thread = getattr(self, "_loop_watchdog_thread", None)
        if thread is not None and thread.is_alive():
            return
        self._loop_watchdog_thread = threading.Thread(
            target=self._loop_watchdog, name="tg-loop-watchdog", daemon=True
        )
        self._loop_watchdog_thread.start()

    def _touch_loop_heartbeat(self) -> None:
        self._loop_heartbeat = time.monotonic()

    def _loop_thread_stack(self) -> str:
        frame = sys._current_frames().get(getattr(self, "_loop_thread_id", None))
        if frame is None:
            return "стек недоступен"
        return "".join(traceback.format_stack(frame))

    def _loop_watchdog(self) -> None:
        """
        Цикл Telegram живёт в своём потоке. Если в нём выполняется синхронный вызов
        (например, запрос к Playerok), бот целиком перестаёт отвечать, а в логе тишина.
        Сторож снаружи замечает это и пишет, на какой строке поток занят.
        """
        stall_reported_at = None
        stall_beat = 0.0
        silence_reported = False
        while True:
            time.sleep(LOOP_PROBE_INTERVAL)
            loop = getattr(self, "loop", None)
            if loop is None:
                continue
            try:
                loop.call_soon_threadsafe(self._touch_loop_heartbeat)
            except RuntimeError:
                logger.error(
                    f"{Fore.LIGHTRED_EX}Цикл Telegram-бота остановлен — бот не будет отвечать до перезапуска."
                )
                return

            now = time.monotonic()
            stalled_for = now - self._loop_heartbeat
            if stalled_for >= LOOP_STALL_SECONDS:
                if stall_reported_at is None or now - stall_reported_at >= LOOP_STALL_REPEAT_SECONDS:
                    if stall_reported_at is None:
                        stall_beat = self._loop_heartbeat
                    logger.warning(
                        f"Telegram-бот не отвечает уже {int(stalled_for)} сек: его поток занят. "
                        f"Сейчас он выполняет:\n{self._loop_thread_stack()}"
                    )
                    stall_reported_at = now
                continue
            if stall_reported_at is not None:
                logger.warning(f"Telegram-бот снова отвечает (был занят ~{int(self._loop_heartbeat - stall_beat)} сек)")
                stall_reported_at = None

            # Цикл живой, но от Telegram ни ответов, ни ошибок — поллинг не идёт
            tracker = self.connection_tracker
            if tracker.consecutive_failures == 0 and tracker.last_ok:
                silent_for = now - max(tracker.last_ok, tracker.last_fail)
                if silent_for >= POLLING_SILENCE_SECONDS and not silence_reported:
                    logger.warning(
                        f"Telegram-бот {int(silent_for // 60)} мин. не получал ответов от Telegram и не видел ошибок — "
                        f"похоже, поллинг остановился. Перезапустите бота, если он не отвечает."
                    )
                    silence_reported = True
                elif silent_for < POLLING_SILENCE_SECONDS:
                    silence_reported = False

    async def _select_startup_route(self) -> None:
        """При запуске находит рабочий способ: основной, затем запасные по порядку."""
        config = sett.get("config")
        api_cfg = tgc.get_api_cfg(config)
        preferred = tgc.preferred_route(config)
        if not api_cfg.get("auto_fallback", True):
            if self.active_route != preferred:
                await self._apply_route(preferred, config)
            return
        chain = tgc.route_chain(config, preferred)
        if len(chain) < 2:
            if self.active_route != preferred:
                await self._apply_route(preferred, config)
            return
        # Основной способ (у кого настроен прокси — прокси) проверяем 3 раза,
        # чтобы разовый сбой при запуске не увёл бота с него.
        found, results = await tgc.find_working_route(
            api_cfg.get("token"), config, preferred=preferred, preferred_attempts=3
        )
        for r in results:
            if not r.ok:
                logger.warning(
                    f"Telegram {tgc.describe_route(r.route, config)}: {tgc.describe_reason(r.reason)}"
                )
        if not found:
            # Ни один способ не прошёл проверку — не переключаемся вслепую, остаёмся на текущем.
            return
        if found.route != self.active_route:
            await self._apply_route(found.route, config)
        if found and found.route != preferred:
            logger.warning(
                f"Основной способ ({tgc.ROUTE_TITLES[preferred]}) не работает, запускаюсь на запасном: "
                f"{tgc.describe_route(found.route, config)}"
            )
            import time as _time
            self._last_return_attempt = _time.monotonic()



    async def _update_bot_commands(self):
        """
        Обновляет список команд бота, добавляя команды из плагинов.
          
        Метод собирает команды из всех загруженных плагинов, которые имеют команды,
        и добавляет их в список команд бота. Это позволяет плагинам добавлять свои
        команды в автодополнение Telegram.
        
        Обрабатывает ошибки для каждого плагина отдельно, чтобы сбой одного плагина
        не влиял на работу остальных.
        """
        try:
            config = sett.get("config")
            # Стандартные команды бота
            commands = [
                BotCommand(command="start", description="🦭 Главное меню"),
            ]
            
            # Команды администратора (добавляются только если пользователь авторизован)
            commands.extend([
                BotCommand(command="profile", description="🏠 Профиль Playerok"),
                BotCommand(command="deals", description="🧾 Поиск сделок"),
                BotCommand(command="items", description="📦 Товары аккаунта"),
                BotCommand(command="chats", description="💬 Чаты аккаунта"),
                BotCommand(command="restart", description="🔄 Перезагрузить бота"),
                BotCommand(command="update", description="⬆️ Обновить бота"),
                BotCommand(command="playerok_status", description="🔰 Проверить авторизацию в аккаунте"),
                # BotCommand(command="power_off", description="⚡ Выключить бота"), #todo продумать логику при автозапуске, пока спряу
                BotCommand(command="logs", description="📜 Показать логи"),
                BotCommand(command="sys", description="🧪 Диагностика системы"),
                BotCommand(command="watermark", description="©️ Водяной знак"),
                BotCommand(command="fingerprint", description="🧑‍💻 Фингерпринт устройства"),
                BotCommand(command="config_backup", description="💾 Backup конфига"),

            ])
            
            def _normalize_command(raw: str) -> str | None:
                cmd = (raw or "").strip()
                if cmd.startswith("/"):
                    cmd = cmd[1:]
                cmd = cmd.strip().lower()
                if not cmd:
                    return None
                if not re.fullmatch(r"[a-z0-9_]{1,32}", cmd):
                    return None
                return cmd
            
            # Добавляем команды из плагинов
            for plugin in get_plugins():
                if hasattr(plugin, 'bot_commands') and plugin.bot_commands:
                    try:
                        plugin_cmds = plugin.bot_commands
                        if callable(plugin_cmds):
                            plugin_cmds = plugin_cmds()
                        if asyncio.iscoroutine(plugin_cmds):
                            plugin_cmds = await plugin_cmds
                        if not isinstance(plugin_cmds, (list, tuple)):
                            raise TypeError(
                                f"BOT_COMMANDS must be list/tuple, got {type(plugin_cmds).__name__}"
                            )
 
                        added = 0
                        
                        for cmd in plugin_cmds:
                            # Конвертируем tuple/list в BotCommand
                            if isinstance(cmd, (tuple, list)) and len(cmd) >= 2:
                                normalized = _normalize_command(str(cmd[0]))
                                if not normalized:
                                    logger.warning(
                                        f"Команда плагина {plugin.meta.name} пропущена (invalid): {cmd[0]!r}"
                                    )
                                    continue
                                commands.append(BotCommand(
                                    command=normalized,
                                    description=cmd[1]
                                ))
                                added += 1
                            elif isinstance(cmd, BotCommand):
                                normalized = _normalize_command(cmd.command)
                                if not normalized:
                                    logger.warning(
                                        f"Команда плагина {plugin.meta.name} пропущена (invalid): {cmd.command!r}"
                                    )
                                    continue
                                commands.append(
                                    BotCommand(command=normalized, description=cmd.description)
                                )
                                added += 1

                        logger.info(
                            f"Команды плагина {plugin.meta.name} добавлены: {added}"
                        )
                    except Exception as e:
                        logger.error(f"Ошибка получения команд из плагина {plugin.meta.name}: {e}")
            
            # Устанавливаем обновленный список команд
            if not any(getattr(cmd, "command", None) == "api_errors" for cmd in commands):
                commands.append(BotCommand(command="api_errors", description="🚨 Ошибки API"))
            await self.bot.set_my_commands(commands)
            logger.info(f"set_my_commands: установлено команд = {len(commands)}")
            
        except Exception as e:
            logger.error(f"Ошибка при обновлении команд бота: {e}")
    
    async def _set_main_menu(self):

        await self._update_bot_commands()

    async def _set_short_description(self):
        """Устанавливает короткое описание бота (раздел Bio в Telegram)."""
        try:
            short_description = (
                "📢 Канал: @SealPlayerok\n"
                "💬 Чат: @SealPlayerokChat\n"
                "🤖 Бот: @SealPlayerokBot"
            )
            # Очищаем и заново выставляем short description для default/ru/en,
            # чтобы убрать остатки старых значений в разных локалях Telegram-клиента.
            for lang in (None, "ru", "en"):
                clear_kwargs = {"short_description": ""}
                set_kwargs = {"short_description": short_description}
                if lang:
                    clear_kwargs["language_code"] = lang
                    set_kwargs["language_code"] = lang
                await self.bot.set_my_short_description(**clear_kwargs)
                await self.bot.set_my_short_description(**set_kwargs)
        except Exception:
            pass

    async def _set_description(self):
        """Устанавливает полное описание бота с короткими ссылками."""
        try:
            description = textwrap.dedent(f"""
🦭 SealPlayerokBot v{VERSION}

Бот-помощник для автоматизации работы с маркетплейсом Playerok.com

✨ Возможности:
• Вечный онлайн
• Авто-восстановление товаров
• Авто-выдача
• Авто-ответ
• Уведомления о сделках
• Вызов продавца в чат
• И многое другое

🔗 Ссылки:
• Канал: @SealPlayerok
• Чат: @SealPlayerokChat
• Бот: @SealPlayerokBot
• GitHub: github.com/leizov/Seal-Playerok-Bot

🦭 Разработчик: {DEVELOPER}
            """).strip()
            await self.bot.set_my_description(description=description)
        except Exception:
            pass

    def _build_playerok_startup_status_text(self, active: bool, details: str | None = None) -> str:
        base_details = str(details or "").strip()
        if not base_details:
            base_details = "Аккаунт активен и готов к работе." if active else "Жду активацию — отправь cookies, и оживлю аккаунт."
        # details — готовый HTML (ссылки, <b> и т.п.); подставляемые в него данные
        # экранирует вызывающий код.
        safe_details = base_details

        playerok_line = (
            "┗ ✅ <b>Playerok</b> — аккаунт активен"
            if active else
            "┗ ⏳ <b>Playerok</b> — жду активацию"
        )
        return (
            f"🦭 <b>Seal Playerok Bot</b> <code>v{VERSION}</code> на связи!\n\n"
            "<b>Статус запуска:</b>\n"
            "┣ ✅ <b>Telegram</b> — запущен\n"
            f"{playerok_line}\n\n"
            f"{safe_details}"
        )

    @staticmethod
    def _load_startup_status_message_ids() -> dict[int, int]:
        config = sett.get("config")
        raw = config.get("telegram", {}).get("bot", {}).get("startup_status_message_ids", {})
        if not isinstance(raw, dict):
            return {}

        parsed: dict[int, int] = {}
        for raw_user_id, raw_message_id in raw.items():
            try:
                user_id = int(raw_user_id)
                message_id = int(raw_message_id)
            except Exception:
                continue
            if user_id <= 0 or message_id <= 0:
                continue
            parsed[user_id] = message_id
        return parsed

    @staticmethod
    def _persist_startup_status_message_ids(ids: dict[int, int]) -> None:
        config = sett.get("config")
        telegram_bot_cfg = config.setdefault("telegram", {}).setdefault("bot", {})
        telegram_bot_cfg["startup_status_message_ids"] = {str(uid): int(mid) for uid, mid in ids.items()}
        sett.set("config", config)

    @staticmethod
    def _get_unique_signed_user_ids(config: dict | None) -> list[int]:
        cfg = config or {}
        raw_users = cfg.get("telegram", {}).get("bot", {}).get("signed_users", [])
        if not isinstance(raw_users, list):
            return []

        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_user_id in raw_users:
            try:
                user_id = int(raw_user_id)
            except Exception:
                continue
            if user_id in seen:
                continue
            seen.add(user_id)
            unique_ids.append(user_id)
        return unique_ids

    async def _upsert_startup_status_message(self, user_id: int, text: str) -> None:
        if not isinstance(user_id, int):
            return

        async with self._startup_status_lock:
            prev_text = self._startup_status_last_text.get(user_id)
            if prev_text == text:
                return

            # Правим только сообщение текущего запуска: id из конфига от прошлого запуска
            # уехал вверх по истории — на него не редактируем, а шлём новое (видно внизу чата).
            sent_this_run = user_id in self._startup_status_last_text
            stored_message_id = self._startup_status_message_ids.get(user_id)
            if sent_this_run and stored_message_id:
                try:
                    await self.bot.edit_message_text(
                        chat_id=user_id,
                        message_id=stored_message_id,
                        text=text,
                        parse_mode="HTML",
                    )
                    self._startup_status_last_text[user_id] = text
                    return
                except Exception:
                    pass

            sent_message = await self.bot.send_message(
                chat_id=user_id,
                text=text,
                parse_mode="HTML",
            )
            self._startup_status_message_ids[user_id] = sent_message.message_id
            self._startup_status_last_text[user_id] = text
            try:
                self._persist_startup_status_message_ids(self._startup_status_message_ids)
            except Exception as e:
                logger.debug(f"Не удалось сохранить startup_status_message_ids: {e}")

    async def ensure_startup_status_for_user(self, user_id: int) -> None:
        text = self._build_playerok_startup_status_text(
            active=self._playerok_startup_active,
            details=self._playerok_startup_details,
        )
        try:
            await self._upsert_startup_status_message(user_id, text)
        except Exception as e:
            logger.debug(f"Не удалось отправить startup-статус user_id={user_id}: {e}")

    def set_playerok_recovery_dialog_active(self, user_id: int | None = None, active: bool = True) -> None:
        with self._recovery_dialog_lock:
            if user_id is None:
                if active:
                    signed_users = sett.get("config").get("telegram", {}).get("bot", {}).get("signed_users", [])
                    normalized_users: set[int] = set()
                    if isinstance(signed_users, list):
                        for raw_user_id in signed_users:
                            try:
                                normalized_users.add(int(raw_user_id))
                            except Exception:
                                continue
                    self._active_recovery_dialog_users = normalized_users
                else:
                    self._active_recovery_dialog_users.clear()
                return

            try:
                normalized_user_id = int(user_id)
            except Exception:
                return

            if active:
                self._active_recovery_dialog_users.add(normalized_user_id)
            else:
                self._active_recovery_dialog_users.discard(normalized_user_id)

    def is_playerok_recovery_dialog_active(self) -> bool:
        with self._recovery_dialog_lock:
            return bool(self._active_recovery_dialog_users)

    async def update_playerok_startup_status(self, active: bool, details: str | None = None) -> None:
        self._playerok_startup_active = bool(active)
        self._playerok_startup_details = str(details or "").strip()

        config = sett.get("config")
        signed_user_ids = self._get_unique_signed_user_ids(config)
        if not signed_user_ids:
            return

        status_text = self._build_playerok_startup_status_text(
            active=self._playerok_startup_active,
            details=self._playerok_startup_details,
        )
        for user_id in signed_user_ids:
            try:
                await self._upsert_startup_status_message(user_id, status_text)
            except Exception as e:
                logger.debug(f"Не удалось обновить startup-статус user_id={user_id}: {e}")

    @staticmethod
    def _is_playerok_onboarding_required(config: dict | None) -> bool:
        cfg = config or {}
        api_cfg = cfg.get("playerok", {}).get("api", {})
        api_key = str(api_cfg.get("api_key") or "").strip()
        if api_key:
            return False
        cookies = str(api_cfg.get("cookies") or "").strip()
        user_agent = str(api_cfg.get("user_agent") or "").strip()
        return not cookies or not user_agent

    async def _ensure_startup_status_and_playerok_prompt(self) -> None:
        config = sett.get("config")
        signed_user_ids = self._get_unique_signed_user_ids(config)
        if not signed_user_ids:
            return

        await self.update_playerok_startup_status(
            active=self._playerok_startup_active,
            details=self._playerok_startup_details,
        )

        if not self._is_playerok_onboarding_required(config):
            self._playerok_activation_prompt_sent = False
            return

        if self._playerok_activation_prompt_sent:
            return

        if self.is_playerok_recovery_dialog_active():
            return

        from core.api_key_migration import seal_onboarding_prompt

        kb = InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="🔑 Войти по API-ключу (рекомендуется)", callback_data="playerok_auth_enter_api_key")],
                [InlineKeyboardButton(text="🍪 Войти по cookies (до 31.01.2027)", callback_data="playerok_auth_enter_cookies")],
                [InlineKeyboardButton(text="⏱ Настрою позже", callback_data="playerok_auth_setup_later")],
            ]
        )
        text = seal_onboarding_prompt()

        sent_any = False
        for user_id in signed_user_ids:
            try:
                await self.bot.send_message(
                    chat_id=user_id,
                    text=text,
                    reply_markup=kb,
                    parse_mode="HTML",
                )
                sent_any = True
            except Exception as e:
                logger.debug(f"Не удалось отправить prompt активации Playerok user_id={user_id}: {e}")

        if sent_any:
            self._playerok_activation_prompt_sent = True


    async def run_bot(self):
        # Миграция старого прокси в новую систему (выполняется один раз)
        from core.proxy_migration import migrate_old_proxy_to_new_system
        migrate_old_proxy_to_new_system()
        
        self.loop = asyncio.get_running_loop()
        self._start_loop_watchdog()
        max_retries = 5  # Максимальное количество попыток подключения
        base_delay = 5  # Базовая задержка в секундах
        
        for attempt in range(1, max_retries + 1):
            try:
                # Выбираем рабочий способ подключения: основной, затем запасные
                try:
                    await self._select_startup_route()
                except Exception as route_error:
                    logger.debug(f"Не удалось выбрать способ подключения к Telegram: {route_error}")

                # Проверяем соединение с Telegram API
                me = await self.bot.get_me()
                logger.info(f"{ACCENT_COLOR}Успешное подключение к Telegram API как @{me.username}")
                
                # Обновляем команды и настройки бота
                await self._update_bot_commands()
                await self._set_short_description()
                await self._set_description()

                try:
                    from .handlers.commands import warmup_start_banner_file_id_cache

                    config = sett.get("config")
                    signed_users = config.get("telegram", {}).get("bot", {}).get("signed_users", [])
                    warmed = await warmup_start_banner_file_id_cache(self.bot, signed_users)
                    if warmed:
                        logger.info("Кэш стартового баннера прогрет при инициализации Telegram-бота.")
                    else:
                        logger.debug("Прогрев кэша стартового баннера пропущен или не выполнен.")
                except Exception as e:
                    logger.debug("Не удалось прогреть кэш стартового баннера при инициализации: %s", e)

                await call_bot_event("ON_TELEGRAM_BOT_INIT", [self])

                try:
                    await self._ensure_startup_status_and_playerok_prompt()
                except Exception as e:
                    logger.debug(f"Не удалось отправить startup-статус/activation prompt: {e}")
                 
                logger.info(f"{ACCENT_COLOR}Telegram бот {Fore.LIGHTCYAN_EX}@{me.username} {ACCENT_COLOR}запущен и активен")
                
                # Запускаем систему объявлений
                try:
                    from announcements import start_announcements_loop
                    await start_announcements_loop(self)
                except Exception as e:
                    logger.warning(f"Не удалось запустить систему объявлений: {e}")
                
                # Запускаем бота с обработкой ошибок
                if self._watchdog_task is None or self._watchdog_task.done():
                    self.connection_tracker.reset()
                    self._watchdog_task = asyncio.create_task(self._connection_watchdog())
                try:
                    await self.dp.start_polling(self.bot, skip_updates=True, handle_signals=False)
                    break  # Выходим из цикла при успешном запуске
                except (TelegramNetworkError, TelegramAPIError) as e:
                    if attempt == max_retries:
                        raise  # Пробрасываем исключение, если попытки исчерпаны
                    logger.warning(f"Ошибка сети/API при запуске бота: {e}")
                    logger.warning(TG_PROXY_HELP_TEXT)
                finally:
                    if self._watchdog_task is not None:
                        self._watchdog_task.cancel()
                        self._watchdog_task = None
                
            except Exception as e:
                if attempt == max_retries:
                    logger.error(f"{Fore.RED}Не удалось подключиться к Telegram API после {max_retries} попыток. Завершение работы.")
                    logger.error(TG_PROXY_HELP_TEXT)
                    raise  # Пробрасываем исключение, если попытки исчерпаны
                
                # Вычисляем экспоненциальную задержку с джиттером
                delay = min(base_delay * (2 ** (attempt - 1)) + random.uniform(0, 1), 60)
                logger.warning(
                    f"{Fore.YELLOW}Ошибка подключения к Telegram API (попытка {attempt}/{max_retries}): {e}"
                    f"{Fore.WHITE} Повторная попытка через {delay:.1f} секунд..."
                )
                logger.warning(TG_PROXY_HELP_TEXT)
                await asyncio.sleep(delay)
                
                # Обновляем токен бота перед следующей попыткой
                if attempt % 3 == 0:  # Обновляем токен каждые 3 попытки
                    try:
                        config = sett.get("config")
                        old_bot = self.bot
                        self.bot = self._build_bot_from_config(config)
                        try:
                            await old_bot.session.close()
                        except Exception:
                            pass
                        logger.info("Обновлен токен бота")
                    except Exception as token_error:
                        logger.error(f"Ошибка при обновлении токена бота: {token_error}")
        

    async def call_seller(self, calling_name: str, chat_id: int | str):
        """
        Пишет админу в Telegram с просьбой о помощи от заказчика.
                
        :param calling_name: Никнейм покупателя.
        :type calling_name: `str`

        :param chat_id: ID чата с заказчиком.
        :type chat_id: `int` or `str`
        """
        config = sett.get("config")
        for user_id in config["telegram"]["bot"]["signed_users"]:
            await self.bot.send_message(
                chat_id=user_id, 
                text=templ.call_seller_text(calling_name, f"https://playerok.com/chats/{chat_id}"),
                reply_markup=templ.destroy_kb(),
                parse_mode="HTML"
            )
        
    async def send_startup_notification(self):
        """
        Отправляет уведомление администратору о запуске бота.
        """
        try:
            config = sett.get("config")
            me = await self.bot.get_me()
            
            # Получаем информацию о системе
            import platform
            import socket
            import datetime
            
            hostname = socket.gethostname()
            ip_address = socket.gethostbyname(hostname)
            current_time = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            
            message = (
                f"🦭 <b>Seal Playerok Bot v{VERSION} активен!</b>\n\n"
                f"• <b>Бот:</b> @{me.username}\n"
                f"• <b>Версия:</b> {VERSION}\n"
                f"• <b>Разработчик:</b> {DEVELOPER}\n"
                f"• <b>Репозиторий:</b> <a href=\"{REPOSITORY}\">GitHub</a>\n"
                f"• <b>Время запуска:</b> {current_time}\n"
                f"• <b>Сервер:</b> {hostname}\n"
                f"• <b>ОС:</b> {platform.system()} {platform.release()}\n\n"
                f"🥰 Милый помощник готов к работе!"
            )
            
            # Отправляем уведомление всем администраторам
            for admin_id in config["telegram"]["bot"].get("signed_users", []):
                try:
                    await self.bot.send_message(
                        chat_id=admin_id,
                        text=message,
                        parse_mode="HTML"
                    )
                except Exception as e:
                    logger.error(f"Не удалось отправить уведомление администратору {admin_id}: {e}")
                    
        except Exception as e:
            logger.error(f"Ошибка при отправке уведомления о запуске: {e}")

    async def _send_safe_html(
        self,
        chat_id: int | str,
        text: str,
        kb: InlineKeyboardMarkup | None = None,
    ) -> None:
        from core.text import plain_text

        safe_text = text if len(text) <= 4096 else text[:4090] + "…"
        try:
            await self.bot.send_message(
                chat_id=chat_id,
                text=safe_text,
                reply_markup=kb,
                parse_mode="HTML",
            )
            return
        except TelegramAPIError as e:
            err_l = str(e).lower()
            if (
                "can't parse entities" not in err_l
                and "message is too long" not in err_l
                and "bad request" not in err_l
            ):
                raise
            fallback = plain_text(text)
            if len(fallback) > 4096:
                fallback = fallback[:4090] + "…"
            logger.warning(f"Telegram не принял HTML для чата {chat_id} ({e}) — отправляю простым текстом")
            await self.bot.send_message(
                chat_id=chat_id,
                text=fallback,
                reply_markup=kb,
                parse_mode=None,
            )

    async def log_event(self, text: str, kb: InlineKeyboardMarkup | None = None):
        """
        Логирует событие в чат TG бота.

        :param text: Текст лога.
        :type text: `str`

        :param kb: Клавиатура с кнопками.
        :type kb: `aiogram.types.InlineKeyboardMarkup` or `None`
        """
        try:
            config = sett.get("config")
            chat_id = config["playerok"]["tg_logging"]["chat_id"]
            if not chat_id:
                signed_users = config["telegram"]["bot"]["signed_users"]
                logger.info(f"Отправка уведомления {len(signed_users)} пользователям: {signed_users}")
                for user_id in signed_users:
                    try:
                        await self._send_safe_html(chat_id=user_id, text=text, kb=kb)
                        logger.info(f"Уведомление успешно отправлено пользователю {user_id}")
                    except TelegramForbiddenError:
                        logger.warning(f"Не удалось отправить уведомление пользователю {user_id}: бот заблокирован")
                    except Exception as e:
                        logger.error(f"Ошибка при отправке уведомления пользователю {user_id}: {e}")
            else:
                logger.info(f"Отправка уведомления в чат {chat_id}")
                try:
                    await self._send_safe_html(
                        chat_id=chat_id,
                        text=f'{text}\n<span class="tg-spoiler">Переключите чат логов на чат с ботом, чтобы отображалась меню с действиями</span>',
                        kb=None,
                    )
                    logger.info(f"Уведомление успешно отправлено в чат {chat_id}")
                except TelegramForbiddenError:
                    logger.warning(f"Не удалось отправить уведомление в чат {chat_id}: бот заблокирован")
                except Exception as e:
                    logger.error(f"Ошибка при отправке уведомления в чат {chat_id}: {e}")
        except Exception as e:
            logger.error(f"Критическая ошибка в log_event: {e}")
