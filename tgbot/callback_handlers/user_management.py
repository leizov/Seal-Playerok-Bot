from __future__ import annotations

import logging
import re

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext

from core.text import esc
from settings import Settings as sett
from .. import callback_datas as calls
from .. import states
from .. import templates as templ
from ..helpful import throw_float_message

router = Router()
logger = logging.getLogger("seal.telegram.users")

_ID_SPLIT_RE = re.compile(r"[\s,;]+")


def parse_user_ids_input(raw_text: str) -> list[int]:
    """Разбирает один или несколько Telegram ID (только положительные целые числа)."""
    tokens = [tok.strip() for tok in _ID_SPLIT_RE.split(str(raw_text or "").strip()) if tok.strip()]
    if not tokens:
        raise ValueError("Отправьте Telegram ID пользователя (только цифры).")

    ids: list[int] = []
    seen: set[int] = set()
    for token in tokens:
        if not token.isdigit():
            raise ValueError(
                f"Некорректный ID «{token[:32]}». Нужен числовой Telegram ID (только цифры, например 123456789)."
            )
        uid = int(token)
        if uid <= 0 or uid > 10**15:
            raise ValueError(f"Некорректный ID «{token[:32]}».")
        if uid not in seen:
            seen.add(uid)
            ids.append(uid)
    return ids


def add_signed_users(user_ids: list[int]) -> tuple[list[int], list[int]]:
    """
    Добавляет пользователей в signed_users, сохраняя первого пользователя как владельца.
    Возвращает ``(added_ids, already_existing_ids)``.
    """
    added: list[int] = []
    already: list[int] = []

    def _mutate(cfg: dict) -> bool:
        bot_cfg = cfg.setdefault("telegram", {}).setdefault("bot", {})
        normalized = templ.get_normalized_signed_users(cfg)
        existing = set(normalized)
        changed = normalized != bot_cfg.get("signed_users", [])
        for uid in user_ids:
            if uid in existing:
                already.append(uid)
            else:
                normalized.append(uid)
                existing.add(uid)
                added.append(uid)
                changed = True
        bot_cfg["signed_users"] = normalized
        return changed

    sett.edit("config", _mutate)
    return added, already


def remove_signed_user(user_id_to_remove: int, actor_id: int) -> None:
    """
    Удаляет пользователя из signed_users.
    Владельца (первого пользователя в списке) и самого себя удалить нельзя.
    """
    def _mutate(cfg: dict) -> bool:
        bot_cfg = cfg.setdefault("telegram", {}).setdefault("bot", {})
        users = templ.get_normalized_signed_users(cfg)
        if user_id_to_remove not in users:
            raise ValueError("Пользователь не найден")
        owner_id = users[0]
        if user_id_to_remove == owner_id:
            raise ValueError("Нельзя удалить владельца бота")
        if user_id_to_remove == int(actor_id):
            raise ValueError("Нельзя удалить самого себя")
        users.remove(user_id_to_remove)
        bot_cfg["signed_users"] = users
        return True

    sett.edit("config", _mutate)


@router.callback_query(F.data == "add_user_by_id")
async def callback_add_user_by_id(callback: CallbackQuery, state: FSMContext):
    await state.set_state(states.SettingsStates.waiting_for_new_user_id)
    await throw_float_message(
        state=state,
        message=callback.message,
        callback=callback,
        text=templ.settings_users_float_text(
            "➕ <b>Добавление пользователя по ID</b>\n\n"
            "Отправьте числовой Telegram ID пользователя (например, <code>123456789</code>).\n"
            "Можно указать несколько ID через пробел, запятую или с новой строки.\n\n"
            "<i>Узнать Telegram ID можно, например, через @userinfobot.</i>"
        ),
        reply_markup=templ.back_kb(calls.SettingsNavigation(to="users").pack()),
    )


@router.message(states.SettingsStates.waiting_for_new_user_id, F.text)
async def handler_waiting_for_new_user_id(message: Message, state: FSMContext):
    try:
        user_ids = parse_user_ids_input(message.text or "")
        added, already = add_signed_users(user_ids)
        await state.set_state(None)

        status_parts: list[str] = []
        if added:
            ids_str = ", ".join(f"<code>{uid}</code>" for uid in added)
            label = "Добавлен пользователь" if len(added) == 1 else "Добавлены пользователи"
            status_parts.append(f"✅ {label}: {ids_str}")
            logger.info("➕ Пользователь %s добавил в signed_users: %s", message.from_user.id, added)
        if already:
            ids_str = ", ".join(f"<code>{uid}</code>" for uid in already)
            status_parts.append(f"ℹ️ Уже в списке: {ids_str}")

        notice = "\n".join(status_parts)
        await throw_float_message(
            state=state,
            message=message,
            text=f"{notice}\n\n{templ.settings_users_text()}",
            reply_markup=templ.settings_users_kb(),
        )
    except Exception as e:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.settings_users_float_text(f"❌ {esc(str(e))}"),
            reply_markup=templ.back_kb(calls.SettingsNavigation(to="users").pack()),
        )


@router.callback_query(F.data.startswith("remove_user:"))
async def callback_remove_user(callback: CallbackQuery, state: FSMContext):
    try:
        user_id_to_remove = int(callback.data.split(":")[1])
        remove_signed_user(user_id_to_remove, callback.from_user.id)
        logger.info("🗑 Пользователь %s удалён пользователем %s", user_id_to_remove, callback.from_user.id)

        await throw_float_message(
            state=state,
            message=callback.message,
            text=f"✅ Пользователь <code>{user_id_to_remove}</code> успешно удалён.\n\n{templ.settings_users_text()}",
            reply_markup=templ.settings_users_kb(),
            callback=callback,
        )
    except Exception as e:
        from core.text import esc
        error_msg = esc(str(e) or "Произошла ошибка при удалении пользователя")
        await throw_float_message(
            state=state,
            message=callback.message,
            text=f"❌ {error_msg}\n\n{templ.settings_users_text()}",
            reply_markup=templ.settings_users_kb(),
            callback=callback,
        )


@router.callback_query(F.data == "switch_password_auth_enabled")
async def callback_switch_password_auth(callback: CallbackQuery, state: FSMContext):
    try:
        def _toggle(cfg: dict) -> bool:
            bot_cfg = cfg.setdefault("telegram", {}).setdefault("bot", {})
            bot_cfg["password_auth_enabled"] = not bot_cfg.get("password_auth_enabled", True)
            return True

        sett.edit("config", _toggle)

        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_users_text(),
            reply_markup=templ.settings_users_kb(),
            callback=callback,
        )
    except Exception as e:
        from core.text import esc
        error_msg = esc(str(e) or "Произошла ошибка при изменении настроек")
        await throw_float_message(
            state=state,
            message=callback.message,
            text=f"❌ {error_msg}",
            reply_markup=templ.settings_users_kb(),
            callback=callback,
        )
