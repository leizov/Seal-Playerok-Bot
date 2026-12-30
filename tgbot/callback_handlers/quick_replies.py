import asyncio

from aiogram import Router, F
from aiogram.types import CallbackQuery, Message, InlineKeyboardMarkup
from aiogram.fsm.context import FSMContext

from core.text import esc, safe_error
from settings import Settings as sett
from plbot.placeholders import format_template, placeholders_help
from .. import callback_datas as calls
from ..templates.quick_replies import (
    settings_quick_replies_text, settings_quick_replies_kb,
    quick_reply_select_kb, quick_reply_delete_kb,
    quick_reply_edit_kb, find_quick_reply_name
)
from ..templates.main import do_action_text, back_kb
from ..states.quick_replies import QuickReplyStates
from ..helpful import action_guard, get_playerok_bot

router = Router()


def _serialize_inline_kb(reply_markup: InlineKeyboardMarkup | None) -> dict | None:
    if reply_markup is None:
        return None
    try:
        return reply_markup.model_dump(exclude_none=True)
    except Exception:
        return None


def _deserialize_inline_kb(payload: dict | None) -> InlineKeyboardMarkup | None:
    if not isinstance(payload, dict):
        return None
    try:
        return InlineKeyboardMarkup.model_validate(payload)
    except Exception:
        return None


def _extract_disable_preview(message: Message) -> bool | None:
    options = getattr(message, "link_preview_options", None)
    if options is None:
        return None
    try:
        return bool(getattr(options, "is_disabled", False))
    except Exception:
        return None


@router.callback_query(calls.QuickReplyAction.filter(F.action == "add"))
async def callback_add_quick_reply(callback: CallbackQuery, state: FSMContext):
    """Активирует режим добавления новой заготовки"""
    await state.set_state(QuickReplyStates.waiting_for_name)
    await callback.message.edit_text(
        do_action_text("📝 <b>Введите название заготовки:</b>\n\n<i>Например: Приветствие, Спасибо, Ожидание</i>"),
        reply_markup=back_kb(calls.SettingsNavigation(to="quick_replies").pack()),
        parse_mode="HTML"
    )
    await callback.answer()


# Message handlers перенесены в tgbot/handlers/states_quick_replies.py


@router.callback_query(calls.QuickReplyAction.filter(F.action == "edit"))
async def callback_edit_quick_reply_select(callback: CallbackQuery, state: FSMContext):
    """Показывает список заготовок для редактирования"""
    quick_replies = sett.get("quick_replies")
    if not quick_replies:
        await callback.answer("❌ Нет заготовок для редактирования", show_alert=True)
        return
    
    await callback.message.edit_text(
        do_action_text("✏️ <b>Выберите заготовку для редактирования:</b>"),
        reply_markup=quick_reply_edit_kb(),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(calls.QuickReplyAction.filter(F.action == "confirm_edit"))
async def callback_confirm_edit_quick_reply(callback: CallbackQuery, callback_data: calls.QuickReplyAction, state: FSMContext):
    """Активирует режим редактирования заготовки"""
    reply_name = find_quick_reply_name(callback_data.reply_name)
    if reply_name is None:
        await callback.answer("❌ Заготовка не найдена", show_alert=True)
        return
    await state.update_data(reply_name=reply_name)
    await state.set_state(QuickReplyStates.editing_text)
    
    quick_replies = sett.get("quick_replies")
    current_text = quick_replies.get(reply_name, "")
    
    await callback.message.edit_text(
        do_action_text(f"✏️ <b>Редактирование заготовки '{esc(reply_name)}'</b>\n\n<b>Текущий текст:</b>\n{esc(current_text)}\n\n{placeholders_help('chat')}\n\n📝 <b>Введите новый текст:</b>"),
        reply_markup=back_kb(calls.SettingsNavigation(to="quick_replies").pack()),
        parse_mode="HTML"
    )
    await callback.answer()


# Message handler для editing_text перенесён в tgbot/handlers/states_quick_replies.py


@router.callback_query(calls.QuickReplyAction.filter(F.action == "delete"))
async def callback_delete_quick_reply_select(callback: CallbackQuery, state: FSMContext):
    """Показывает список заготовок для удаления"""
    quick_replies = sett.get("quick_replies")
    if not quick_replies:
        await callback.answer("❌ Нет заготовок для удаления", show_alert=True)
        return
    
    await callback.message.edit_text(
        do_action_text("🗑 <b>Выберите заготовку для удаления:</b>"),
        reply_markup=quick_reply_delete_kb(),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(calls.QuickReplyAction.filter(F.action == "confirm_delete"))
async def callback_confirm_delete_quick_reply(callback: CallbackQuery, callback_data: calls.QuickReplyAction, state: FSMContext):
    """Удаляет выбранную заготовку"""
    reply_name = find_quick_reply_name(callback_data.reply_name)
    if reply_name is not None:
        def _del(replies):
            replies = replies if isinstance(replies, dict) else {}
            replies.pop(reply_name, None)
            return replies
        sett.edit("quick_replies", _del)
        await callback.answer(f"✅ Заготовка '{reply_name}' удалена!", show_alert=True)
    else:
        await callback.answer("❌ Заготовка не найдена", show_alert=True)
    
    await callback.message.edit_text(
        settings_quick_replies_text(),
        reply_markup=settings_quick_replies_kb(),
        parse_mode="HTML"
    )


@router.callback_query(calls.RememberUsername.filter(F.do == "quick_reply"))
async def callback_show_quick_replies(callback: CallbackQuery, callback_data: calls.RememberUsername, state: FSMContext):
    """Показывает список заготовок для отправки пользователю"""
    quick_replies = sett.get("quick_replies")
    if not quick_replies:
        await callback.answer("❌ Нет заготовок. Создайте их в настройках бота.", show_alert=True)
        return

    back_text = (
        getattr(callback.message, "html_text", None)
        or getattr(callback.message, "html_caption", None)
        or getattr(callback.message, "text", None)
        or getattr(callback.message, "caption", None)
    )
    if not back_text:
        back_text = do_action_text("⬅️ Возвращаемся назад...")
    await state.update_data(
        quick_reply_back_ctx={
            "text": back_text,
            "reply_markup": _serialize_inline_kb(callback.message.reply_markup),
            "disable_web_page_preview": _extract_disable_preview(callback.message),
        }
    )
    
    await callback.message.edit_text(
        do_action_text(f"📋 <b>Выберите заготовку для отправки пользователю {esc(callback_data.name)}:</b>"),
        reply_markup=quick_reply_select_kb(callback_data.name),
        parse_mode="HTML"
    )
    await callback.answer()


@router.callback_query(calls.QuickReplyAction.filter(F.action == "cancel_send"))
async def callback_cancel_send_quick_reply(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    back_ctx = data.get("quick_reply_back_ctx") if isinstance(data, dict) else None

    text = None
    reply_markup = None
    if isinstance(back_ctx, dict):
        text = back_ctx.get("text")
        reply_markup = _deserialize_inline_kb(back_ctx.get("reply_markup"))
        disable_preview = back_ctx.get("disable_web_page_preview")
    else:
        disable_preview = None

    try:
        if text:
            edit_kwargs = {
                "text": text,
                "reply_markup": reply_markup,
                "parse_mode": "HTML",
            }
            if isinstance(disable_preview, bool):
                edit_kwargs["disable_web_page_preview"] = disable_preview
            await callback.message.edit_text(**edit_kwargs)
        else:
            await callback.message.delete()
    except Exception:
        if text:
            await callback.message.edit_text(text, reply_markup=reply_markup)
        else:
            await callback.message.delete()

    await state.update_data(quick_reply_back_ctx=None)
    await callback.answer()


@router.callback_query(calls.QuickReplySelect.filter())
async def callback_send_quick_reply(callback: CallbackQuery, callback_data: calls.QuickReplySelect, state: FSMContext):
    """Отправляет выбранную заготовку пользователю"""
    quick_replies = sett.get("quick_replies") or {}
    reply_name = find_quick_reply_name(callback_data.reply_name)
    reply_text = quick_replies.get(reply_name) if reply_name else None

    if not reply_text:
        await callback.answer("❌ Заготовка не найдена", show_alert=True)
        return

    with action_guard(f"qr:{callback_data.username}:{reply_name}") as acquired:
        if not acquired:
            await callback.answer("⏳ Отправка уже выполняется...", show_alert=False)
            return
        try:
            playerok_bot = get_playerok_bot()
            if not playerok_bot or not playerok_bot.account:
                await callback.answer("❌ Нет подключения к Playerok", show_alert=True)
                return
            # Получаем чат по username и отправляем сообщение без блокировки Telegram event loop
            chat = await asyncio.to_thread(playerok_bot.account.get_chat_by_username, callback_data.username)
            if not chat:
                await callback.answer(f"❌ Чат с пользователем {callback_data.username} не найден", show_alert=True)
                return
            rendered = format_template(reply_text, username=callback_data.username, chat_id=chat.id)
            sent = await asyncio.to_thread(playerok_bot.send_message, chat.id, rendered)
            if sent is None:
                await callback.answer("❌ Не удалось отправить сообщение в чат", show_alert=True)
                return
            await callback.answer(f"✅ Отправлено пользователю {callback_data.username}", show_alert=True)
            await callback.message.edit_text(
                f"✅ Сообщение отправлено пользователю <b>{esc(callback_data.username)}</b>\n\n"
                f"<b>Заготовка:</b> {esc(reply_name)}\n"
                f"<b>Текст:</b>\n{esc(rendered)}",
                parse_mode="HTML"
            )
        except Exception as e:
            await callback.answer(f"❌ Ошибка отправки: {safe_error(e, limit=180)}", show_alert=True)
