import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from settings import Settings as sett

from .. import callback_datas as calls


def get_normalized_signed_users(config: dict | None = None) -> list[int]:
    """Возвращает нормализованный список ID авторизованных пользователей (первый — владелец)."""
    cfg = config if isinstance(config, dict) else (sett.get("config") or {})
    raw_users = cfg.get("telegram", {}).get("bot", {}).get("signed_users", [])
    if not isinstance(raw_users, list):
        return []
    result: list[int] = []
    seen: set[int] = set()
    for raw in raw_users:
        try:
            uid = int(raw)
        except (TypeError, ValueError):
            continue
        if uid <= 0 or uid in seen:
            continue
        seen.add(uid)
        result.append(uid)
    return result


def get_owner_user_id(config: dict | None = None) -> int | None:
    """Первый авторизованный пользователь — владелец бота."""
    users = get_normalized_signed_users(config)
    return users[0] if users else None


def settings_users_text():
    config = sett.get("config")
    password_auth_enabled = config["telegram"]["bot"].get("password_auth_enabled", True)
    users = get_normalized_signed_users(config)

    # Собираем построчно: textwrap.dedent ломался, когда список пользователей
    # был многострочным (строки списка без отступа -> весь текст сдвигался).
    lines = [
        "👥 <b>Пользователи</b>",
        "",
        f"🔐 <b>Вход по паролю:</b> {'🟢 включён' if password_auth_enabled else '🔴 выключен'}",
        "",
        f"<b>Авторизованные пользователи ({len(users)}):</b>",
    ]
    if users:
        for index, user_id in enumerate(users):
            branch = "┗" if index == len(users) - 1 else "┣"
            if index == 0:
                lines.append(f"{branch} 👑 (Владелец) <code>{user_id}</code>")
            else:
                lines.append(f"{branch} 👤 <code>{user_id}</code>")
    else:
        lines.append("❌ Нет авторизованных пользователей")
    lines += ["", "Выберите действие ↓"]
    return "\n".join(lines)


def settings_users_kb():
    config = sett.get("config")
    password_auth_enabled = config["telegram"]["bot"].get("password_auth_enabled", True)
    users = get_normalized_signed_users(config)

    builder = InlineKeyboardBuilder()

    password_status = "🟢 Включен" if password_auth_enabled else "🔴 Выключен"
    builder.row(
        InlineKeyboardButton(
            text=f"🔐 Вход по паролю: {password_status}",
            callback_data="switch_password_auth_enabled",
        )
    )
    builder.row(
        InlineKeyboardButton(
            text="➕ Добавить пользователя по ID",
            callback_data="add_user_by_id",
        )
    )

    # Владельца (первого пользователя) удалить нельзя — показываем кнопки удаления только для остальных
    for user_id in users[1:]:
        builder.row(
            InlineKeyboardButton(
                text=f"❌ Удалить пользователя {user_id}",
                callback_data=f"remove_user:{user_id}",
            )
        )

    builder.row(
        InlineKeyboardButton(
            text="⬅️ Назад",
            callback_data=calls.MenuPagination(page=1).pack(),
        )
    )

    return builder.as_markup()


def settings_users_float_text(placeholder: str):
    return textwrap.dedent(f"""
        ⚙️ <b>Настройки → 👥 Управление пользователями</b>
        \n{placeholder}
    """)
