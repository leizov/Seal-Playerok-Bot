import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from core.text import esc, mask_api_key
from settings import Settings as sett

from .. import callback_datas as calls


def settings_auth_text():
    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    api_key_raw = str(api_cfg.get("api_key") or "").strip()
    api_key = f"<code>{esc(mask_api_key(api_key_raw))}</code>" if api_key_raw else "❌ Не задано"
    token_raw = str(api_cfg.get("token") or "")
    token = esc(token_raw[:5]) + ("*" * 10) if token_raw else "❌ Не задано"
    cookies_status = "Привязаны" if str(api_cfg.get("cookies") or "").strip() else "❌ Не заданы"
    user_agent = esc(api_cfg.get("user_agent") or "❌ Не задано")
    txt = textwrap.dedent(f"""
        ⚙️ <b>Настройки → 🔑 Авторизация</b>

        🔑 <b>API-ключ:</b> {api_key}
        🍪 <b>Cookies:</b> {cookies_status}
        🔐 <b>Токен:</b> {token}
        🎩 <b>User-Agent:</b> {user_agent}

        Выберите параметр для изменения ↓
    """)
    return txt


def settings_auth_kb():
    config = sett.get("config")
    api_cfg = config["playerok"]["api"]
    api_key_raw = str(api_cfg.get("api_key") or "").strip()
    api_key_btn = mask_api_key(api_key_raw) if api_key_raw else "❌ Не задан"
    cookies_status = "Привязаны" if str(api_cfg.get("cookies") or "").strip() else "❌ Не заданы"
    user_agent = api_cfg.get("user_agent") or "❌ Не задано"
    rows = [
        [InlineKeyboardButton(text=f"🔑 API-ключ: {api_key_btn}", callback_data="enter_api_key")],
    ]
    rows.extend([
        [InlineKeyboardButton(text=f"🍪 Cookies: {cookies_status}", callback_data="enter_token")],
        [InlineKeyboardButton(text=f"🎩 User-Agent: {user_agent}", callback_data="enter_user_agent")],
        [
        InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.SettingsNavigation(to="default").pack()),
        InlineKeyboardButton(text="🔄️ Обновить", callback_data=calls.SettingsNavigation(to="auth").pack())
        ]
    ])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def settings_auth_float_text(placeholder: str):
    txt = textwrap.dedent(f"""
        ⚙️ <b>Настройки → 🔑 Авторизация</b>
        \n{placeholder}
    """)
    return txt
