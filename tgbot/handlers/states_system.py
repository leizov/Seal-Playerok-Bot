from __future__ import annotations

import asyncio
import html
import json
import logging
from datetime import datetime

from aiogram import F, Router, types
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from core.proxy_utils import normalize_proxy, validate_proxy
from core.security import hash_password, is_password_hashed, verify_password
from settings import Settings as sett

from .. import states
from .. import templates as templ
from ..cookie_guide import build_cookie_collection_instruction, build_cookie_parse_error_text
from ..helpful import random_user_agent, throw_float_message, user_agent_error


router = Router()
logger = logging.getLogger("seal.auth")


AUTH_CANCEL_CB = "playerok_auth_cancel"
AUTH_SETUP_LATER_CB = "playerok_auth_setup_later"
AUTH_ENTER_API_KEY_CB = "playerok_auth_enter_api_key"
AUTH_ENTER_COOKIES_CB = "playerok_auth_enter_cookies"
AUTH_ENTER_UA_CB = "playerok_auth_enter_ua"
AUTH_SKIP_UA_CB = "playerok_auth_skip_ua"
AUTH_ENTER_PROXY_CB = "playerok_auth_enter_proxy"
AUTH_SKIP_PROXY_CB = "playerok_auth_skip_proxy"

# Точка входа в recovery открывается извне (playerokbot/telegrambot при разлогине),
# значение менять нельзя. Старые cancel/setup_later строки матчим для совместимости
# с уже отрисованными у пользователя клавиатурами.
RECOVERY_OPEN_CB = "playerok_recovery_open"
_AUTH_CANCEL_CBS = {AUTH_CANCEL_CB, "playerok_recovery_cancel", "playerok_onboarding_cancel"}
_AUTH_SETUP_LATER_CBS = {AUTH_SETUP_LATER_CB, "playerok_recovery_setup_later", "playerok_onboarding_setup_later"}

_SET_COOKIE_ATTRS = {
    "path",
    "domain",
    "expires",
    "max-age",
    "secure",
    "httponly",
    "samesite",
    "priority",
    "partitioned",
}


def _onboarding_required(config: dict | None) -> bool:
    cfg = config or {}
    api_cfg = cfg.get("playerok", {}).get("api", {})
    api_key = str(api_cfg.get("api_key") or "").strip()
    if api_key:
        return False
    cookies = str(api_cfg.get("cookies") or "").strip()
    user_agent = str(api_cfg.get("user_agent") or "").strip()
    return not cookies or not user_agent


def _is_valid_user_agent(user_agent: str) -> bool:
    return user_agent_error(user_agent) is None


def _pick_random_user_agent() -> str:
    return random_user_agent()


def _parse_cookie_header(cookie_header: str) -> dict[str, str]:
    parsed: dict[str, str] = {}
    raw = str(cookie_header or "").strip()
    if not raw:
        return parsed

    if raw.lower().startswith("cookie:"):
        raw = raw.split(":", 1)[1].strip()

    for separator in ("\n", "\r", "\t"):
        raw = raw.replace(separator, ";")

    for part in raw.split(";"):
        chunk = part.strip()
        if not chunk or "=" not in chunk:
            continue
        key, value = chunk.split("=", 1)
        key = key.strip()
        if not key:
            continue
        if key.lower() in _SET_COOKIE_ATTRS:
            continue
        parsed[key] = value.strip()
    return parsed


def _parse_cookie_json_payload(payload: object) -> dict[str, str]:
    parsed: dict[str, str] = {}

    def _add_cookie(name: object, value: object) -> None:
        key = str(name or "").strip()
        if not key:
            return
        if key.lower() in _SET_COOKIE_ATTRS:
            return
        parsed[key] = str(value or "").strip()

    def _walk(node: object) -> None:
        if node is None:
            return

        if isinstance(node, str):
            header_map = _parse_cookie_header(node)
            for key, value in header_map.items():
                _add_cookie(key, value)
            return

        if isinstance(node, dict):
            name = node.get("name")
            if name is not None and "value" in node:
                _add_cookie(name, node.get("value"))
                return

            for container_key in ("cookies", "cookie", "items", "data", "result"):
                if container_key in node:
                    _walk(node.get(container_key))

            # Fallback: плоский map вида {"token":"...", "__ddg5_":"..."}.
            for key, value in node.items():
                if isinstance(value, (dict, list, tuple, set)):
                    continue
                if str(key or "").strip().lower() in _SET_COOKIE_ATTRS:
                    continue
                if str(key or "").strip().lower() in {"name", "value"}:
                    continue
                _add_cookie(key, value)

            for value in node.values():
                if isinstance(value, (dict, list, tuple)):
                    _walk(value)
            return

        if isinstance(node, (list, tuple, set)):
            for item in node:
                _walk(item)

    _walk(payload)
    return parsed


def _decode_file_bytes(raw_bytes: bytes) -> str:
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw_bytes.decode(encoding)
        except Exception:
            continue
    return raw_bytes.decode("utf-8", errors="replace")


async def _extract_cookie_map_from_message(message: types.Message) -> tuple[dict[str, str], str]:
    if message.text:
        cookie_map = _parse_cookie_header(message.text)
        if cookie_map:
            return cookie_map, ""
        return {}, "Не удалось распознать cookies из текста."

    document = message.document
    if document is None:
        return {}, "Отправьте cookies текстом, .txt или .json файлом."

    file_name = str(document.file_name or "").strip()
    file_name_l = file_name.lower()
    is_txt_file = bool(file_name_l) and file_name_l.endswith(".txt")
    is_json_file = bool(file_name_l) and file_name_l.endswith(".json")
    if file_name and not (is_json_file or is_txt_file):
        return {}, "Поддерживаются только .txt и .json файлы с cookies."

    file_size = int(document.file_size or 0)
    if file_size > 2 * 1024 * 1024:
        return {}, "Файл с cookies слишком большой (максимум 2 МБ)."

    try:
        file_info = await message.bot.get_file(document.file_id)
        downloaded_file = await message.bot.download_file(file_info.file_path)
        if isinstance(downloaded_file, bytes):
            raw_bytes = downloaded_file
        else:
            raw_bytes = downloaded_file.read()
    except Exception:
        return {}, "Не удалось скачать файл с cookies."

    try:
        payload_text = _decode_file_bytes(raw_bytes)
    except Exception:
        return {}, "Не удалось прочитать файл с cookies."

    if is_txt_file:
        cookie_map = _parse_cookie_header(payload_text)
        if cookie_map:
            return cookie_map, ""
        return {}, "В .txt файле не найдено валидных cookies."

    cookie_map: dict[str, str] = {}
    try:
        parsed_payload = json.loads(payload_text)
        cookie_map = _parse_cookie_json_payload(parsed_payload)
    except Exception:
        cookie_map = {}

    if not cookie_map:
        # Fallback: иногда в .json отправляют просто header-string.
        cookie_map = _parse_cookie_header(payload_text)

    if cookie_map:
        return cookie_map, ""

    return {}, "В .json файле не найдено валидных cookies."


def _serialize_cookie_map(cookie_map: dict[str, str]) -> str:
    if not cookie_map:
        return ""
    ordered_keys: list[str] = []
    if "token" in cookie_map:
        ordered_keys.append("token")
    if "auid" in cookie_map and "auid" not in ordered_keys:
        ordered_keys.append("auid")
    for key in sorted(cookie_map.keys()):
        if key not in ordered_keys:
            ordered_keys.append(key)
    return "; ".join(f"{key}={cookie_map[key]}" for key in ordered_keys)


def _extract_token_for_probe(cookie_map: dict[str, str], fallback_token: str) -> str:
    token_from_cookie = str(cookie_map.get("token") or "").strip()
    if token_from_cookie:
        return token_from_cookie
    refresh_from_cookie = str(cookie_map.get("refresh") or "").strip()
    if refresh_from_cookie:
        return refresh_from_cookie
    return str(fallback_token or "").strip()


def _auth_cancel_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="❌ Отмена", callback_data=AUTH_CANCEL_CB)],
        ]
    )


def _auth_ua_input_kb() -> InlineKeyboardMarkup:
    """Под запросом User-Agent и под ошибкой ввода: можно сразу пропустить (случайный UA)."""
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="⏭ Пропустить", callback_data=AUTH_SKIP_UA_CB)],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=AUTH_CANCEL_CB)],
        ]
    )


def _auth_onboarding_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Войти по API-ключу (рекомендуется)", callback_data=AUTH_ENTER_API_KEY_CB)],
            [InlineKeyboardButton(text="🍪 Войти по cookies (до 31.01.2027)", callback_data=AUTH_ENTER_COOKIES_CB)],
            [InlineKeyboardButton(text="⏱ Настрою позже", callback_data=AUTH_SETUP_LATER_CB)],
        ]
    )


def _auth_api_key_onboarding_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🍪 Войти по cookies (до 31.01.2027)", callback_data=AUTH_ENTER_COOKIES_CB)],
            [InlineKeyboardButton(text="⏱ Настрою позже", callback_data=AUTH_SETUP_LATER_CB)],
        ]
    )


def _auth_cookie_input_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Войти по API-ключу (рекомендуется)", callback_data=AUTH_ENTER_API_KEY_CB)],
            [InlineKeyboardButton(text="⏱ Настрою позже", callback_data=AUTH_SETUP_LATER_CB)],
        ]
    )


def _auth_ua_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🎩 Ввести User-Agent", callback_data=AUTH_ENTER_UA_CB)],
            [InlineKeyboardButton(text="⏭ Пропустить", callback_data=AUTH_SKIP_UA_CB)],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=AUTH_CANCEL_CB)],
        ]
    )


def _auth_proxy_choice_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🌐 Указать прокси", callback_data=AUTH_ENTER_PROXY_CB)],
            [InlineKeyboardButton(text="⏭ Пропустить", callback_data=AUTH_SKIP_PROXY_CB)],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=AUTH_CANCEL_CB)],
        ]
    )


def _recovery_start_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="🔑 Ввести API-ключ (рекомендуется)", callback_data=AUTH_ENTER_API_KEY_CB)],
            [InlineKeyboardButton(text="📥 Отправить cookies", callback_data=RECOVERY_OPEN_CB)],
            [InlineKeyboardButton(text="❌ Отмена", callback_data=AUTH_CANCEL_CB)],
        ]
    )


def _setup_later_hint_text() -> str:
    return (
        "ℹ️ Настройте позже.\n\n"
        "Для настройки пропишите /start → Главное меню → Аккаунт → API-ключ"
    )


def _auth_mode(data: dict | None) -> str:
    return "recovery" if str((data or {}).get("auth_mode")) == "recovery" else "onboarding"


def _auth_cookies_instruction_text(mode: str) -> str:
    if mode == "recovery":
        return build_cookie_collection_instruction("🛡 <b>Нужны новые cookies от аккаунта Playerok</b>")
    return (
        build_cookie_collection_instruction(
            "🧭 <b>Пошаговый мастер активации Playerok</b>\n\n"
            "Шаг 1/3: отправьте <b>cookies</b>."
        )
        + "\n\nПосле cookies я предложу шаги с User-Agent и прокси, затем проверю авторизацию тестовым запросом."
    )


def _auth_ua_choice_text(mode: str) -> str:
    if mode == "recovery":
        return "✅ Cookies получены.\n\nХотите ввести User-Agent перед повторной авторизацией?"
    return "✅ Cookies получены.\n\nШаг 2/3: хотите ввести User-Agent вручную?"


def _auth_proxy_choice_text(mode: str) -> str:
    if mode == "recovery":
        return "Укажите прокси для проверки cookies или пропустите шаг."
    return (
        "Шаг 3/3: укажите прокси для проверки cookies.\n"
        "Можно пропустить шаг и проверить без прокси."
    )


def _auth_proxy_prompt_text() -> str:
    return (
        "🌐 Отправьте прокси для Playerok.\n\n"
        "Поддерживаемые форматы:\n"
        "• <code>ip:port</code>\n"
        "• <code>user:pass@ip:port</code>\n"
        "• <code>socks5://user:pass@ip:port</code>\n\n"
        "<i>Если вы ставите бота на хост/VDS, обязательно подключите прокси для Playerok "
        "(<b>желательно RU региона</b>).</i>\n"
        "Купить: <a href=\"https://proxyline.net?ref=448587\">proxyline.net</a>"
    )


async def _sync_startup_status_for_user(user_id: int) -> None:
    from ..telegrambot import get_telegram_bot

    tg_bot = get_telegram_bot()
    if tg_bot is None:
        return
    try:
        await tg_bot.ensure_startup_status_for_user(user_id)
    except Exception as e:
        logger.debug(f"Не удалось обновить startup-статус для user_id={user_id}: {e}")


def _set_recovery_dialog_active(user_id: int, active: bool) -> None:
    from ..telegrambot import get_telegram_bot

    tg_bot = get_telegram_bot()
    if tg_bot is None:
        return
    try:
        tg_bot.set_playerok_recovery_dialog_active(user_id=user_id, active=active)
    except Exception as e:
        logger.debug(f"Не удалось обновить флаг recovery-диалога user_id={user_id}: {e}")


async def _attempt_playerok_reconnect() -> tuple[bool, str]:
    from plbot.playerokbot import get_playerok_bot

    pl_bot = get_playerok_bot()
    if pl_bot is None:
        return False, "Экземпляр Playerok бота ещё не готов. Повторите попытку через несколько секунд."

    try:
        reconnect_result = await asyncio.to_thread(pl_bot.reconnect)
        if isinstance(reconnect_result, tuple) and len(reconnect_result) == 2:
            return bool(reconnect_result[0]), str(reconnect_result[1] or "")
        return False, "Неожиданный ответ от процедуры переподключения."
    except Exception as e:
        return False, f"Ошибка переподключения: {e}"


async def _probe_playerok_credentials(
        *,
        cookie_header: str,
        cookie_map: dict[str, str],
        user_agent: str,
        proxy: str,
        fallback_token: str,
        requests_timeout: int,
) -> tuple[bool, str]:
    from playerokapi.account import Account

    token_for_probe = _extract_token_for_probe(cookie_map, fallback_token)
    if not token_for_probe:
        return False, "В cookies не найден token/refresh, а в текущем конфиге token пустой."

    explicit_token = str(cookie_map.get("token") or "").strip()
    if not explicit_token and not str(cookie_map.get("refresh") or "").strip():
        explicit_token = str(fallback_token or "").strip()

    def _worker() -> tuple[bool, str]:
        # Изолированный экземпляр, чтобы неудачная проверка не портила живой синглтон Account
        account = object.__new__(Account)
        try:
            account.__init__(
                token=explicit_token,
                cookies=cookie_header,
                user_agent=user_agent,
                requests_timeout=requests_timeout,
                proxy=proxy or None,
                persist_cookies=False,
            )
            account.get()
            if isinstance(getattr(account, "cookies", None), dict) and account.cookies:
                cookie_map.clear()
                cookie_map.update(account.cookies)
            username = str(getattr(account, "username", "") or "").strip()
            if username:
                return True, f"Авторизация подтверждена: @{username}"
            return True, "Авторизация подтверждена тестовым запросом."
        finally:
            try:
                curl_session = getattr(account, "_Account__curl_session", None)
                if curl_session is not None:
                    curl_session.close()
            except Exception:
                pass

    try:
        return await asyncio.to_thread(_worker)
    except Exception as e:
        return False, str(e)


async def _probe_playerok_api_key(
        *,
        api_key: str,
        proxy: str,
        requests_timeout: int,
) -> tuple[bool, str]:
    from playerokapi.account import Account, clean_api_key

    try:
        cleaned = clean_api_key(api_key)
    except ValueError as e:
        return False, str(e)
    if not cleaned:
        return False, "API-ключ пустой."

    def _worker() -> tuple[bool, str]:
        account = object.__new__(Account)
        try:
            account.__init__(
                api_key=cleaned,
                requests_timeout=requests_timeout,
                proxy=proxy or None,
                persist_cookies=False,
            )
            account.get()
            username = str(getattr(account, "username", "") or "").strip()
            if username:
                return True, f"Авторизация по API-ключу подтверждена: @{username}"
            return True, "Авторизация по API-ключу подтверждена тестовым запросом."
        finally:
            try:
                curl_session = getattr(account, "_Account__curl_session", None)
                if curl_session is not None:
                    curl_session.close()
            except Exception:
                pass

    try:
        return await asyncio.to_thread(_worker)
    except Exception as e:
        return False, str(e)


def _build_probe_error_text(reason: str) -> str:
    safe_reason = html.escape(reason or "неизвестно")
    return (
        "❌ <b>Cookies не прошли тестовую проверку</b>\n\n"
        "Конфиг не изменён. Отправьте новые cookies.\n\n"
        f"Техническая причина: <code>{safe_reason}</code>\n\n"
        f"{build_cookie_collection_instruction()}"
    )


_AUTH_FLOW_KEYS = (
    "auth_mode",
    "auth_cookie_header",
    "auth_user_agent",
    "auth_prefer_random_ua",
    "auth_proxy_input",
)


async def _reset_auth_flow_data(state: FSMContext, auth_mode: str | None = None) -> None:
    """Сбрасывает поля мастера авторизации, не затирая accent_message_id плавающего меню."""
    data = dict(await state.get_data() or {})
    for key in _AUTH_FLOW_KEYS:
        data.pop(key, None)
    if auth_mode is not None:
        data["auth_mode"] = auth_mode
    await state.set_data(data)


async def _start_playerok_onboarding(message: types.Message, state: FSMContext) -> None:
    from core.api_key_migration import seal_onboarding_prompt

    _set_recovery_dialog_active(message.from_user.id, True)
    await state.set_state(None)
    await _reset_auth_flow_data(state, auth_mode="onboarding")
    await throw_float_message(
        state=state,
        message=message,
        text=seal_onboarding_prompt(),
        reply_markup=_auth_onboarding_choice_kb(),
    )


async def _handle_auth_cookies_input(message: types.Message, state: FSMContext) -> None:
    data = await state.get_data()
    mode = _auth_mode(data)
    cookie_map, parse_error = await _extract_cookie_map_from_message(message)
    cookie_header = _serialize_cookie_map(cookie_map)
    if not cookie_map or not cookie_header:
        safe_parse_error = html.escape(parse_error or "Проверьте формат данных и попробуйте снова.")
        await throw_float_message(
            state=state,
            message=message,
            text=build_cookie_parse_error_text(safe_parse_error),
            reply_markup=_auth_cookie_input_kb(),
        )
        return

    await state.update_data(auth_cookie_header=cookie_header)
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_choose_user_agent)
    await throw_float_message(
        state=state,
        message=message,
        text=_auth_ua_choice_text(mode),
        reply_markup=_auth_ua_choice_kb(),
    )


async def _run_auth_probe(
        message: types.Message,
        state: FSMContext,
        chosen_proxy: str,
        actor_user_id: int,
) -> None:
    data = await state.get_data()
    mode = _auth_mode(data)
    cookie_header = str(data.get("auth_cookie_header") or "").strip()
    if not cookie_header:
        await state.set_state(states.SystemStates.waiting_for_playerok_auth_cookies)
        await _reset_auth_flow_data(state, auth_mode=mode)
        await throw_float_message(
            state=state,
            message=message,
            text=build_cookie_collection_instruction("⚠️ Не найдены cookies для проверки. Отправьте их снова."),
            reply_markup=_auth_cookie_input_kb(),
        )
        return

    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    cookie_map = _parse_cookie_header(cookie_header)
    fallback_token = str(api_cfg.get("token") or "").strip()

    candidate_user_agent = str(data.get("auth_user_agent") or "").strip()
    prefer_random_user_agent = bool(data.get("auth_prefer_random_ua"))
    configured_user_agent = str(api_cfg.get("user_agent") or "").strip()
    if prefer_random_user_agent:
        candidate_user_agent = _pick_random_user_agent()
    elif not candidate_user_agent:
        if _is_valid_user_agent(configured_user_agent):
            candidate_user_agent = configured_user_agent
        else:
            candidate_user_agent = _pick_random_user_agent()

    if not _is_valid_user_agent(candidate_user_agent):
        candidate_user_agent = _pick_random_user_agent()

    requests_timeout = int(api_cfg.get("requests_timeout") or 10)
    proxy_value = str(chosen_proxy or "").strip()

    await throw_float_message(
        state=state,
        message=message,
        text="⏳ Проверяю cookies и прокси тестовым запросом...",
        reply_markup=templ.destroy_kb(),
    )

    probe_ok, probe_message = await _probe_playerok_credentials(
        cookie_header=cookie_header,
        cookie_map=cookie_map,
        user_agent=candidate_user_agent,
        proxy=proxy_value,
        fallback_token=fallback_token,
        requests_timeout=requests_timeout,
    )
    if not probe_ok:
        await state.set_state(states.SystemStates.waiting_for_playerok_auth_cookies)
        await _reset_auth_flow_data(state, auth_mode=mode)
        await throw_float_message(
            state=state,
            message=message,
            text=(
                "❌ <b>Проверка cookies не пройдена</b>\n\n"
                f"Техническая причина: <code>{html.escape(probe_message or 'неизвестно')}</code>\n\n"
                f"{_auth_cookies_instruction_text(mode)}"
            ),
            reply_markup=_auth_cookie_input_kb(),
            delete_user_message=False,
        )
        return

    refreshed_cookie_header = _serialize_cookie_map(cookie_map) or cookie_header
    api_cfg["cookies"] = refreshed_cookie_header
    token_from_cookie = str(cookie_map.get("token") or "").strip()
    if token_from_cookie:
        api_cfg["token"] = token_from_cookie
    api_cfg["user_agent"] = candidate_user_agent
    api_cfg["proxy"] = proxy_value
    sett.set("config", config)

    await _finalize_auth(message=message, state=state, mode=mode, actor_user_id=actor_user_id)


async def _finalize_auth(
        message: types.Message,
        state: FSMContext,
        mode: str,
        actor_user_id: int,
) -> None:
    if mode == "recovery":
        await state.set_state(None)
        await _reset_auth_flow_data(state)
        await throw_float_message(
            state=state,
            message=message,
            text="✅ Cookies валидны. Выполняю переподключение...",
            reply_markup=templ.destroy_kb(),
            delete_user_message=False,
        )
        success, reconnect_message = await _attempt_playerok_reconnect()
        if success:
            _set_recovery_dialog_active(actor_user_id, False)
            await _sync_startup_status_for_user(actor_user_id)
            await throw_float_message(
                state=state,
                message=message,
                text=templ.menu_text(),
                reply_markup=templ.menu_kb(page=0),
                delete_user_message=False,
            )
            return

        await state.set_state(states.SystemStates.waiting_for_playerok_auth_cookies)
        await _reset_auth_flow_data(state, auth_mode="recovery")
        await throw_float_message(
            state=state,
            message=message,
            text=(
                "❌ <b>Переподключение пока не удалось</b>\n\n"
                f"{html.escape(reconnect_message or 'Неизвестная ошибка')}\n\n"
                f"{_auth_cookies_instruction_text('recovery')}"
            ),
            reply_markup=_auth_cookie_input_kb(),
            delete_user_message=False,
        )
        return

    await state.set_state(None)
    await _reset_auth_flow_data(state)
    await throw_float_message(
        state=state,
        message=message,
        text="⏳ Проверяю авторизацию в Playerok с новыми параметрами...",
        reply_markup=templ.destroy_kb(),
        delete_user_message=False,
    )

    success, reconnect_message = await _attempt_playerok_reconnect()
    if success:
        _set_recovery_dialog_active(actor_user_id, False)
        await _sync_startup_status_for_user(actor_user_id)
        await throw_float_message(
            state=state,
            message=message,
            text=templ.menu_text(),
            reply_markup=templ.menu_kb(page=0),
            delete_user_message=False,
        )
        return

    fail_text = (
        "⚠️ <b>Активация Playerok пока не удалась</b>\n\n"
        f"{html.escape(reconnect_message or 'Неизвестная ошибка')}\n\n"
        "Можно сразу запустить recovery через cookies:"
    )
    await throw_float_message(
        state=state,
        message=message,
        text=fail_text,
        reply_markup=_recovery_start_kb(),
        delete_user_message=False,
    )


async def notify_auth_event(user: types.User, event_type: str, success: bool):
    """
    Уведомляет всех пользователей о событии авторизации.

    :param user: пользователь, который пытается войти
    :param event_type: тип события (login/register)
    :param success: успешно ли
    """
    from ..telegrambot import get_telegram_bot

    tg_bot = get_telegram_bot()
    if not tg_bot:
        return

    config = sett.get("config")
    signed_users = config["telegram"]["bot"].get("signed_users", [])

    user_info = f"@{user.username}" if user.username else f"ID: {user.id}"
    user_full = f"{user.full_name} ({user_info})"
    time_str = datetime.now().strftime("%H:%M:%S")

    if success:
        if event_type == "register":
            text = (
                f"🆕 <b>Новая регистрация в боте!</b>\n\n"
                f"👤 <b>Пользователь:</b> {user_full}\n"
                f"🆔 <b>ID:</b> <code>{user.id}</code>\n"
                f"🕐 <b>Время:</b> {time_str}"
            )
        else:
            text = (
                f"🔓 <b>Авторизация в боте</b>\n\n"
                f"👤 <b>Пользователь:</b> {user_full}\n"
                f"🆔 <b>ID:</b> <code>{user.id}</code>\n"
                f"🕐 <b>Время:</b> {time_str}"
            )

        for uid in signed_users:
            if uid != user.id:
                try:
                    await tg_bot.bot.send_message(uid, text, parse_mode="HTML")
                except Exception as e:
                    logger.warning(f"Не удалось отправить уведомление пользователю {uid}: {e}")


@router.message(states.SystemStates.waiting_for_password, F.text)
async def handler_waiting_for_password(message: types.Message, state: FSMContext):
    try:
        await state.set_state(None)
        config = sett.get("config")
        stored_password = config["telegram"]["bot"]["password"]
        entered_password = message.text.strip()
        user = message.from_user

        user_info = f"@{user.username}" if user.username else f"ID: {user.id}"

        password_valid = False
        need_hash_migration = False
        if is_password_hashed(stored_password):
            password_valid = verify_password(entered_password, stored_password)
        else:
            password_valid = entered_password == stored_password
            need_hash_migration = password_valid

        if not password_valid:
            logger.warning(f"⚠️ Неудачная попытка входа: {user.full_name} ({user_info}) - ID: {user.id}")
            raise Exception("❌ Неверный ключ-пароль.")

        raw_signed_users = config["telegram"]["bot"].get("signed_users", [])
        normalized_signed_users: list[int] = []
        seen_signed_users: set[int] = set()
        if isinstance(raw_signed_users, list):
            for raw_uid in raw_signed_users:
                try:
                    uid = int(raw_uid)
                except Exception:
                    continue
                if uid in seen_signed_users:
                    continue
                seen_signed_users.add(uid)
                normalized_signed_users.append(uid)
        config["telegram"]["bot"]["signed_users"] = normalized_signed_users

        is_new_user = user.id not in seen_signed_users
        if is_new_user:
            config["telegram"]["bot"]["signed_users"].append(user.id)
            logger.info(f"✅ Новый пользователь зарегистрирован: {user.full_name} ({user_info}) - ID: {user.id}")
        else:
            logger.info(f"✅ Пользователь авторизован: {user.full_name} ({user_info}) - ID: {user.id}")

        if need_hash_migration:
            config["telegram"]["bot"]["password"] = hash_password(stored_password)

        sett.set("config", config)
        await notify_auth_event(user, "register" if is_new_user else "login", success=True)
        await _sync_startup_status_for_user(user.id)

        fresh_config = sett.get("config")
        if _onboarding_required(fresh_config):
            await _start_playerok_onboarding(message=message, state=state)
            return

        _set_recovery_dialog_active(user.id, False)

        await throw_float_message(
            state=state,
            message=message,
            text=templ.menu_text(),
            reply_markup=templ.menu_kb(page=0),
        )
    except Exception as e:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.sign_text(e),
            reply_markup=templ.destroy_kb(),
        )


@router.callback_query(F.data.in_(_AUTH_CANCEL_CBS))
async def callback_auth_cancel(callback: types.CallbackQuery, state: FSMContext):
    current_state = await state.get_state()
    data = await state.get_data()
    mode = _auth_mode(data)
    # На вводе прокси возвращаем пользователя к выбору прокси (меню с кнопками)
    if (
        current_state == states.SystemStates.waiting_for_playerok_auth_proxy.state
        and bool(data.get("auth_proxy_input"))
    ):
        await state.update_data(auth_proxy_input=False)
        await state.set_state(states.SystemStates.waiting_for_playerok_auth_proxy)
        _set_recovery_dialog_active(callback.from_user.id, True)
        await throw_float_message(
            state=state,
            message=callback.message,
            callback=callback,
            text=_auth_proxy_choice_text(mode),
            reply_markup=_auth_proxy_choice_kb(),
        )
        return

    if current_state == states.SystemStates.waiting_for_playerok_auth_user_agent.state:
        await state.set_state(states.SystemStates.waiting_for_playerok_auth_choose_user_agent)
        _set_recovery_dialog_active(callback.from_user.id, True)
        await throw_float_message(
            state=state,
            message=callback.message,
            callback=callback,
            text=_auth_ua_choice_text(mode),
            reply_markup=_auth_ua_choice_kb(),
        )
        return

    await state.set_state(None)
    await _reset_auth_flow_data(state)
    _set_recovery_dialog_active(callback.from_user.id, False)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=templ.menu_text(),
        reply_markup=templ.menu_kb(page=0),
    )


@router.callback_query(F.data.in_(_AUTH_SETUP_LATER_CBS))
async def callback_auth_setup_later(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await _reset_auth_flow_data(state)
    _set_recovery_dialog_active(callback.from_user.id, False)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=_setup_later_hint_text(),
        reply_markup=templ.menu_kb(page=0),
    )


@router.callback_query(F.data == RECOVERY_OPEN_CB)
async def callback_recovery_open(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_cookies)
    await _reset_auth_flow_data(state, auth_mode="recovery")
    _set_recovery_dialog_active(callback.from_user.id, True)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=_auth_cookies_instruction_text("recovery"),
        reply_markup=_auth_cookie_input_kb(),
    )


@router.message(states.SystemStates.waiting_for_playerok_auth_cookies, F.text)
async def handler_auth_cookies_text(message: types.Message, state: FSMContext):
    await _handle_auth_cookies_input(message, state)


@router.message(states.SystemStates.waiting_for_playerok_auth_cookies, F.document)
async def handler_auth_cookies_document(message: types.Message, state: FSMContext):
    await _handle_auth_cookies_input(message, state)


@router.callback_query(
    states.SystemStates.waiting_for_playerok_auth_choose_user_agent,
    F.data == AUTH_ENTER_UA_CB,
)
async def callback_auth_enter_ua(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_user_agent)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text="🎩 Отправьте User-Agent вашего браузера.",
        reply_markup=_auth_ua_input_kb(),
    )


@router.callback_query(
    StateFilter(
        states.SystemStates.waiting_for_playerok_auth_choose_user_agent,
        states.SystemStates.waiting_for_playerok_auth_user_agent,
    ),
    F.data == AUTH_SKIP_UA_CB,
)
async def callback_auth_skip_ua(callback: types.CallbackQuery, state: FSMContext):
    """«⏭ Пропустить»: без подтверждения подставляет случайный User-Agent
    (и при первой настройке, и при повторном подключении)."""
    data = await state.get_data()
    mode = _auth_mode(data)
    await state.update_data(
        auth_user_agent="",
        auth_prefer_random_ua=True,
    )
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_proxy)
    ua_note = "⏭ Будет использован случайный User-Agent.\n\n"
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=ua_note + _auth_proxy_choice_text(mode),
        reply_markup=_auth_proxy_choice_kb(),
    )


@router.message(states.SystemStates.waiting_for_playerok_auth_user_agent, F.text)
async def handler_auth_user_agent(message: types.Message, state: FSMContext):
    data = await state.get_data()
    mode = _auth_mode(data)
    user_agent = message.text.strip()
    ua_error = user_agent_error(user_agent)
    if ua_error:
        await throw_float_message(
            state=state,
            message=message,
            text=f"{ua_error}\n\nОтправьте корректное значение ещё раз.",
            reply_markup=_auth_ua_input_kb(),
        )
        return

    await state.update_data(
        auth_user_agent=user_agent,
        auth_prefer_random_ua=False,
    )
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_proxy)
    await throw_float_message(
        state=state,
        message=message,
        text="✅ User-Agent принят.\n\n" + _auth_proxy_choice_text(mode),
        reply_markup=_auth_proxy_choice_kb(),
    )


@router.callback_query(
    states.SystemStates.waiting_for_playerok_auth_proxy,
    F.data == AUTH_ENTER_PROXY_CB,
)
async def callback_auth_enter_proxy(callback: types.CallbackQuery, state: FSMContext):
    await state.update_data(auth_proxy_input=True)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=_auth_proxy_prompt_text(),
        reply_markup=_auth_cancel_kb(),
    )


@router.callback_query(
    states.SystemStates.waiting_for_playerok_auth_proxy,
    F.data == AUTH_SKIP_PROXY_CB,
)
async def callback_auth_skip_proxy(callback: types.CallbackQuery, state: FSMContext):
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text="⏭ Проверяю cookies без прокси.",
        reply_markup=templ.destroy_kb(),
    )
    await _run_auth_probe(
        message=callback.message,
        state=state,
        chosen_proxy="",
        actor_user_id=callback.from_user.id,
    )


@router.message(states.SystemStates.waiting_for_playerok_auth_proxy, F.text)
async def handler_auth_proxy(message: types.Message, state: FSMContext):
    proxy_value = message.text.strip()
    if not proxy_value or proxy_value in {"-", "skip", "пропустить", "Пропустить"}:
        await _run_auth_probe(
            message=message,
            state=state,
            chosen_proxy="",
            actor_user_id=message.from_user.id,
        )
        return

    try:
        validate_proxy(proxy_value)
        normalized_proxy = normalize_proxy(proxy_value)
    except Exception as e:
        await throw_float_message(
            state=state,
            message=message,
            text=f"❌ Некорректный прокси: {html.escape(str(e))}",
            reply_markup=_auth_cancel_kb(),
        )
        return

    await _run_auth_probe(
        message=message,
        state=state,
        chosen_proxy=normalized_proxy,
        actor_user_id=message.from_user.id,
    )


@router.callback_query(F.data == AUTH_ENTER_COOKIES_CB)
async def callback_auth_enter_cookies(callback: types.CallbackQuery, state: FSMContext):
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_cookies)
    await _reset_auth_flow_data(state, auth_mode="onboarding")
    _set_recovery_dialog_active(callback.from_user.id, True)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=_auth_cookies_instruction_text("onboarding"),
        reply_markup=_auth_cookie_input_kb(),
    )


@router.callback_query(F.data == AUTH_ENTER_API_KEY_CB)
async def callback_auth_enter_api_key(callback: types.CallbackQuery, state: FSMContext):
    from core.api_key_migration import seal_api_key_enter_prompt

    data = await state.get_data()
    mode = _auth_mode(data)
    _set_recovery_dialog_active(callback.from_user.id, True)
    await state.set_state(states.SystemStates.waiting_for_playerok_auth_api_key)
    await _reset_auth_flow_data(state, auth_mode=mode)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=seal_api_key_enter_prompt(),
        reply_markup=_auth_api_key_onboarding_kb() if mode == "onboarding" else _auth_cancel_kb(),
    )


@router.message(states.SystemStates.waiting_for_playerok_auth_api_key, F.text)
async def handler_auth_api_key(message: types.Message, state: FSMContext):
    from core.text import esc, mask_api_key, safe_error
    from playerokapi.account import clean_api_key

    data = await state.get_data()
    mode = _auth_mode(data)
    retry_kb = _auth_api_key_onboarding_kb() if mode == "onboarding" else _auth_cancel_kb()
    raw_text = message.text or ""

    # Удаляем сообщение с API-ключом из чата сразу
    try:
        await message.delete()
    except Exception:
        pass

    try:
        cleaned_key = clean_api_key(raw_text)
        if not cleaned_key or len(cleaned_key) < 8:
            raise ValueError("API-ключ слишком короткий или пустой.")
    except Exception as e:
        await throw_float_message(
            state=state,
            message=message,
            text=(
                f"❌ <b>Некорректный API-ключ:</b> <code>{esc(safe_error(e))}</code>\n\n"
                "Скопируйте ключ с playerok.com/api-keys и отправьте ещё раз."
            ),
            reply_markup=retry_kb,
            delete_user_message=False,
        )
        return

    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    await throw_float_message(
        state=state,
        message=message,
        text="⏳ Проверяю API-ключ Playerok тестовым запросом...",
        reply_markup=templ.destroy_kb(),
        delete_user_message=False,
    )

    probe_ok, probe_message = await _probe_playerok_api_key(
        api_key=cleaned_key,
        proxy=str(api_cfg.get("proxy") or ""),
        requests_timeout=int(api_cfg.get("requests_timeout") or 10),
    )
    if not probe_ok:
        await throw_float_message(
            state=state,
            message=message,
            text=(
                "❌ <b>Проверка API-ключа не пройдена</b>\n\n"
                f"Причина: <code>{esc(safe_error(probe_message))}</code>\n\n"
                "Отправьте корректный ключ с playerok.com/api-keys."
            ),
            reply_markup=retry_kb,
            delete_user_message=False,
        )
        return

    def _save_key(cfg: dict) -> None:
        cfg["playerok"]["api"]["api_key"] = cleaned_key

    sett.edit("config", _save_key)
    logger.info(f"🔑 API-ключ Playerok сохранён в мастере авторизации ({mask_api_key(cleaned_key)})")
    await _finalize_auth(message=message, state=state, mode=mode, actor_user_id=message.from_user.id)
