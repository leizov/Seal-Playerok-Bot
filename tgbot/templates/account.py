import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from core.text import display_proxy, esc, mask_api_key
from settings import Settings as sett
from .. import callback_datas as calls


def account_text():
    config = sett.get("config")
    api_cfg = config["playerok"]["api"]

    # API-ключ и cookies с маскировкой
    api_key = str(api_cfg.get("api_key") or "").strip()
    api_key_display = esc(mask_api_key(api_key)) if api_key else "❌ Не задан"
    token = str(api_cfg.get("token") or "")
    token_display = esc(f"{token[:5]}{'*' * min(len(token) - 5, 8)}" if len(token) > 5 else token) if token else "❌ Не задан"
    cookies_status = "Привязаны" if str(api_cfg.get("cookies") or "").strip() else "❌ Не заданы"

    # User-Agent
    user_agent_raw = str(api_cfg.get("user_agent") or "").strip()
    user_agent = esc(user_agent_raw) if user_agent_raw else "❌ Не задан"

    # Прокси (без пароля)
    proxy_raw = str(api_cfg.get("proxy") or "").strip()
    proxy = esc(display_proxy(proxy_raw)) if proxy_raw else "❌ Не задан"

    # Таймаут
    timeout = api_cfg.get("requests_timeout", 30)

    txt = textwrap.dedent(f"""
        👤 <b>Управление аккаунтом</b>

        <b>Текущие настройки:</b>
        ┣ API-ключ: <code>{api_key_display}</code>
        ┣ Cookies: <b>{cookies_status}</b>
        ┣ Токен: <code>{token_display}</code>
        ┣ User-Agent: <code>{user_agent}</code>
        ┣ Прокси: <code>{proxy}</code>
        ┗ Таймаут запросов: <b>{timeout} сек</b>

        Выберите параметр для изменения ↓
    """)
    return txt


def account_kb():
    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    has_api_key = bool(str(api_cfg.get("api_key") or "").strip())

    api_key_row = [
        InlineKeyboardButton(
            text="🔑 Изменить API-ключ" if has_api_key else "🔑 Подключить API-ключ (рекомендуется)",
            callback_data="enter_api_key",
        )
    ]
    if has_api_key:
        api_key_row.append(InlineKeyboardButton(text="🗑 Убрать ключ", callback_data="clear_api_key"))

    rows = [api_key_row]
    rows.extend([
        [
            InlineKeyboardButton(
                text="🍪 Изменить cookies",
                callback_data=calls.AccountAction(action="change_token").pack()
            )
        ],
        [
            InlineKeyboardButton(
                text="🔄 Изменить User-Agent",
                callback_data=calls.AccountAction(action="change_user_agent").pack()
            )
        ],
        [
            InlineKeyboardButton(
                text="🔌 Настроить прокси",
                callback_data=calls.AccountAction(action="setup_proxy").pack()
            )
        ],
        [
            InlineKeyboardButton(
                text="⏱ Изменить таймаут",
                callback_data=calls.AccountAction(action="change_timeout").pack()
            )
        ],
        [
            InlineKeyboardButton(
                text="📊 Информация о профиле",
                callback_data=calls.AccountAction(action="profile_info").pack()
            )
        ],
        [
            InlineKeyboardButton(
                text="⬅️ Назад",
                callback_data=calls.MenuNavigation(to="main").pack()
            ),
            InlineKeyboardButton(
                text="🔄 Обновить",
                callback_data=calls.MenuNavigation(to="account").pack()
            )
        ]
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb
