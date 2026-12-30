import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from core.text import display_proxy, esc, mask_api_key
from settings import Settings as sett

from .. import callback_datas as calls


def _get_connected_playerok_username() -> str:
    try:
        from ..helpful import get_playerok_bot

        pb = get_playerok_bot()
        account = getattr(pb, "account", None) if pb else None
        username = str(getattr(account, "username", "") or "").strip()
        if username:
            return f"@{username}"
    except Exception:
        pass
    return "❌ Не выполнен вход"


def settings_account_text():
    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    api_key_raw = str(api_cfg.get("api_key") or "").strip()
    token_raw = str(api_cfg.get("token") or "").strip()
    cookies_raw = str(api_cfg.get("cookies") or "").strip()
    api_key_status = f"<code>{esc(mask_api_key(api_key_raw))}</code> (активен)" if api_key_raw else "❌ Не задан"
    cookies_status = "Привязаны" if cookies_raw else "Отсутствуют"
    token_status = "Привязан" if token_raw else "Отсутствует"
    auth_mode = (
        "🔑 API-ключ"
        if api_key_raw
        else ("🍪 Cookies (до 31.01.2027)" if (cookies_raw or token_raw) else "❌ Не настроен")
    )

    user_agent = esc(api_cfg.get("user_agent") or "❌ Не задан")
    proxy_raw = str(api_cfg.get("proxy") or "").strip()
    proxy = esc(display_proxy(proxy_raw)) if proxy_raw else "❌ Не задан"
    connected_username = esc(_get_connected_playerok_username())
    try:
        from .settings_tgconn import tgconn_short_status
        tg_route = esc(tgconn_short_status())
    except Exception:
        tg_route = "—"

    txt = textwrap.dedent(f"""
        👤 <b>Аккаунт</b>

        <b>Авторизация:</b>
        ┣ ⚡ Режим входа: <b>{auth_mode}</b>
        ┣ 🔑 API-ключ: {api_key_status}
        ┣ 🍪 Cookies: <b>{cookies_status}</b>
        ┣ 🔐 Токен: <b>{token_status}</b>
        ┣ 🪪 Ник аккаунта: <b>{connected_username}</b>
        ┗ 🎩 User-Agent: <b>{user_agent}</b>

        <b>Соединение:</b>
        ┣ 🌐 Прокси Playerok: <b>{proxy}</b>
        ┗ 📡 Подключение к Telegram: <b>{tg_route}</b>

        Выберите параметр для изменения ↓
    """)
    return txt


def settings_account_kb():
    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    has_api_key = bool(str(api_cfg.get("api_key") or "").strip())

    api_key_row = [InlineKeyboardButton(
        text="🔑 Изменить API-ключ" if has_api_key else "🔑 Подключить API-ключ (рекомендуется)",
        callback_data="enter_api_key",
    )]
    if has_api_key:
        api_key_row.append(InlineKeyboardButton(text="🗑 Убрать ключ", callback_data="clear_api_key"))

    rows = [api_key_row]
    rows.extend([
        [InlineKeyboardButton(text="🍪 Изменить cookies", callback_data="enter_token")],
        [InlineKeyboardButton(text="🎩 Изменить User-Agent", callback_data="enter_user_agent")],
    ])

    # Кнопка управления прокси
    rows.append([InlineKeyboardButton(text="🌐 Управление прокси", callback_data=calls.ProxyListPagination(page=0).pack())])
    rows.append([InlineKeyboardButton(text="📡 Подключение к Telegram", callback_data=calls.SettingsNavigation(to="tgconn").pack())])

    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.MenuPagination(page=0).pack())])

    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def settings_account_float_text(placeholder: str):
    txt = textwrap.dedent(f"""
        👤 <b>Аккаунт</b>
        \n{placeholder}
    """)
    return txt
