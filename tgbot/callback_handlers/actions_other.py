import asyncio
import copy

from aiogram import F, Router
from aiogram.types import CallbackQuery
from aiogram.fsm.context import FSMContext
from aiogram.exceptions import TelegramAPIError

from core.auto_deliveries import (
    AUTO_DELIVERY_KIND_MULTI,
    AUTO_DELIVERY_KIND_STATIC,
    DEFAULT_MULTI_FORMAT,
    find_multi_delivery_conflict,
    normalize_auto_deliveries,
)
from core.text import esc, safe_error
from playerokapi.enums import ItemDealStatuses
from settings import Settings as sett

from .. import templates as templ
from .. import callback_datas as calls
from .. import states
from ..helpful import action_guard, throw_float_message
from ..utils.deal_formatter import format_deal_card_text
from ..utils.item_formatter import format_item_card_payload
from .navigation import *
from .pagination import (
    callback_included_restore_items_pagination, 
    callback_excluded_restore_items_pagination,
    callback_included_raise_items_pagination,
    callback_excluded_raise_items_pagination,
    callback_included_auto_complete_items_pagination,
    callback_excluded_auto_complete_items_pagination,
)
from .page import callback_plugin_page


router = Router()


@router.callback_query(F.data == "destroy")
async def callback_back(callback: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    await callback.message.delete()


@router.callback_query(calls.DeleteIncludedRestoreItem.filter())
async def callback_delete_included_restore_item(callback: CallbackQuery, callback_data: calls.DeleteIncludedRestoreItem, state: FSMContext):
    with action_guard(f"del:restore_inc:{callback_data.index}") as acquired:
        if not acquired:
            await callback.answer("⏳ Уже выполняется...", show_alert=False)
            return
        try:
            await state.set_state(None)
            index = callback_data.index
            if index is None:
                raise Exception("❌ Включенный товар не был найден, повторите процесс с самого начала")

            def _remove(items):
                items = items if isinstance(items, dict) else {"included": [], "excluded": []}
                inc = items.setdefault("included", [])
                if index < 0 or index >= len(inc):
                    raise Exception("❌ Включенный товар не был найден")
                inc.pop(index)
                return items

            sett.edit("auto_restore_items", _remove)

            data = await state.get_data()
            last_page = data.get("last_page", 0)
            return await callback_included_restore_items_pagination(callback, calls.IncludedRestoreItemsPagination(page=last_page), state)
        except Exception as e:
            data = await state.get_data()
            last_page = data.get("last_page", 0)
            await throw_float_message(
                state=state,
                message=callback.message,
                text=templ.settings_restore_included_float_text(e),
                reply_markup=templ.back_kb(calls.IncludedRestoreItemsPagination(page=last_page).pack())
            )


@router.callback_query(calls.DeleteExcludedRestoreItem.filter())
async def callback_delete_excluded_restore_item(callback: CallbackQuery, callback_data: calls.DeleteExcludedRestoreItem, state: FSMContext):
    with action_guard(f"del:restore_exc:{callback_data.index}") as acquired:
        if not acquired:
            await callback.answer("⏳ Уже выполняется...", show_alert=False)
            return
        try:
            await state.set_state(None)
            index = callback_data.index
            if index is None:
                raise Exception("❌ Исключенный товар не был найден, повторите процесс с самого начала")

            def _remove(items):
                items = items if isinstance(items, dict) else {"included": [], "excluded": []}
                exc = items.setdefault("excluded", [])
                if index < 0 or index >= len(exc):
                    raise Exception("❌ Исключенный товар не был найден")
                exc.pop(index)
                return items

            sett.edit("auto_restore_items", _remove)

            data = await state.get_data()
            last_page = data.get("last_page", 0)
            return await callback_excluded_restore_items_pagination(callback, calls.ExcludedRestoreItemsPagination(page=last_page), state)
        except Exception as e:
            data = await state.get_data()
            last_page = data.get("last_page", 0)
            await throw_float_message(
                state=state,
                message=callback.message,
                text=templ.settings_restore_excluded_float_text(e),
                reply_markup=templ.back_kb(calls.ExcludedRestoreItemsPagination(page=last_page).pack())
            )


@router.callback_query(calls.RememberUsername.filter(F.do == "send_mess"))
async def callback_remember_username(callback: CallbackQuery, callback_data: calls.RememberUsername, state: FSMContext):
    await state.set_state(None)
    username = callback_data.name
    await state.update_data(username=username)
    await state.set_state(states.ActionsStates.waiting_for_message_text)
    prompt_message = await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.do_action_text(f"💬 Введите <b>сообщение</b> для отправки <b>{esc(username)}</b> ↓"),
        reply_markup=templ.destroy_kb(),
        callback=callback,
        send=True
    )
    if prompt_message:
        await state.update_data(accent_message_id=prompt_message.message_id, write_prompt_message_id=prompt_message.message_id)


@router.callback_query(calls.RememberDealId.filter())
async def callback_remember_deal_id(callback: CallbackQuery, callback_data: calls.RememberDealId, state: FSMContext):
    await state.set_state(None)
    deal_id = callback_data.de_id
    do = callback_data.do
    await state.update_data(deal_id=deal_id)
    confirm_cb = calls.ConfirmDealAction(de_id=deal_id, do=do).pack()
    if do == "refund":
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.do_action_text(f'📦✔️ Подтвердите <b>возврат</b> <a href="https://playerok.com/deal/{esc(deal_id)}">сделки</a> ↓'),
            reply_markup=templ.confirm_kb(confirm_cb=confirm_cb, cancel_cb="destroy"),
            callback=callback,
            send=True
        )
    if do == "complete":
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.do_action_text(f'☑️✔️ Подтвердите <b>выполнение</b> <a href="https://playerok.com/deal/{esc(deal_id)}">сделки</a> ↓'),
            reply_markup=templ.confirm_kb(confirm_cb=confirm_cb, cancel_cb="destroy"),
            callback=callback,
            send=True
        )
        

async def _render_deal_view(
    callback: CallbackQuery,
    state: FSMContext,
    deal_id: str,
    back_cb: str | None = None,
):
    from plbot.playerokbot import get_playerok_bot

    await state.set_state(None)
    plbot = get_playerok_bot()
    if not plbot or not plbot.playerok_account:
        await callback.answer("❌ Нет подключения к Playerok", show_alert=True)
        return

    try:
        try:
            await callback.message.edit_text(
                "🧾 <b>Загружаю сделку...</b>",
                parse_mode="HTML",
                disable_web_page_preview=True
            )
        except TelegramAPIError:
            pass

        full_deal = await asyncio.to_thread(plbot.playerok_account.get_deal, deal_id)
        username = getattr(getattr(full_deal, "user", None), "username", None)
        chat_id = getattr(getattr(full_deal, "chat", None), "id", None)
        chat_id = str(chat_id) if chat_id is not None else None
        text = format_deal_card_text(full_deal)
        reply_markup = templ.deal_view_kb(
            username=username,
            deal_id=deal_id,
            deal_status=getattr(full_deal, "status", None),
            chat_id=chat_id,
            back_cb=back_cb,
        )

        try:
            await callback.message.edit_text(
                text,
                reply_markup=reply_markup,
                parse_mode="HTML",
                disable_web_page_preview=True
            )
        except TelegramAPIError as e:
            err_msg = str(e).lower()
            if "message is too long" in err_msg:
                trimmed_text = text[:3900] + "\n\n<i>⚠️ Карточка сокращена из-за лимита Telegram.</i>"
                await callback.message.edit_text(
                    trimmed_text,
                    reply_markup=reply_markup,
                    parse_mode="HTML",
                    disable_web_page_preview=True
                )
            elif "message is not modified" in err_msg:
                pass
            else:
                raise
        await callback.answer()
    except Exception as e:
        await callback.answer(f"❌ Не удалось открыть сделку: {safe_error(e, limit=180)}", show_alert=True)


@router.callback_query(calls.DealView.filter())
async def callback_deal_view(callback: CallbackQuery, callback_data: calls.DealView, state: FSMContext):
    await _render_deal_view(
        callback=callback,
        state=state,
        deal_id=callback_data.de_id,
    )


@router.callback_query(calls.DealViewFromDeals.filter())
async def callback_deal_view_from_deals(
    callback: CallbackQuery,
    callback_data: calls.DealViewFromDeals,
    state: FSMContext,
):
    await _render_deal_view(
        callback=callback,
        state=state,
        deal_id=callback_data.de_id,
        back_cb=calls.DealsAction(action="open").pack(),
    )


@router.callback_query(calls.DealItemView.filter())
async def callback_deal_item_view(
    callback: CallbackQuery,
    callback_data: calls.DealItemView,
    state: FSMContext,
):
    from plbot.playerokbot import get_playerok_bot

    await state.set_state(None)
    plbot = get_playerok_bot()
    if not plbot or not plbot.playerok_account:
        await callback.answer("❌ Нет подключения к Playerok", show_alert=True)
        return

    deal_id = str(callback_data.de_id or "").strip()
    if not deal_id:
        await callback.answer("❌ Сделка не найдена", show_alert=True)
        return

    try:
        full_deal = await asyncio.to_thread(plbot.playerok_account.get_deal, deal_id)
        deal_item = getattr(full_deal, "item", None)
        item_id = str(getattr(deal_item, "id", "") or "").strip()

        full_item = deal_item
        if item_id:
            try:
                full_item = await asyncio.to_thread(plbot.playerok_account.get_item, id=item_id)
            except Exception:
                # Fallback to item from deal payload when direct item fetch is unavailable.
                full_item = deal_item

        if full_item is None:
            await callback.answer("❌ Товар в сделке не найден", show_alert=True)
            return

        payload = format_item_card_payload(item=full_item, account=plbot.playerok_account)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=payload.get("text", "❌ Не удалось открыть карточку товара"),
            reply_markup=templ.item_card_kb(
                back_cb=calls.DealView(de_id=deal_id).pack(),
                back_text="🧾 Посмотреть сделку",
                item_url=payload.get("item_url") or "https://playerok.com/products/",
                is_owner=False,
                item_status=payload.get("item_status"),
            ),
            callback=callback,
        )
    except Exception as e:
        await callback.answer(f"❌ Не удалось открыть товар: {safe_error(e, limit=180)}", show_alert=True)


async def _execute_deal_action(callback: CallbackQuery, state: FSMContext, deal_id: str | None, do: str):
    from plbot.playerokbot import get_playerok_bot

    await state.set_state(None)
    clean_deal_id = str(deal_id or "").strip()
    if not clean_deal_id:
        await callback.answer("❌ Сделка не найдена. Откройте карточку сделки заново.", show_alert=True)
        return

    plbot = get_playerok_bot()
    if not plbot or not plbot.playerok_account:
        await callback.answer("❌ Нет подключения к Playerok", show_alert=True)
        return

    if do == "refund":
        target_status = ItemDealStatuses.ROLLED_BACK
        success_text = f"✅ По сделке <b>https://playerok.com/deal/{esc(clean_deal_id)}</b> был оформлен возврат"
    elif do == "complete":
        target_status = ItemDealStatuses.SENT
        success_text = f"✅ Сделка <b>https://playerok.com/deal/{esc(clean_deal_id)}</b> была помечена вами, как выполненная"
    else:
        await callback.answer("❌ Неизвестное действие по сделке", show_alert=True)
        return

    with action_guard(f"deal:{do}:{clean_deal_id}") as acquired:
        if not acquired:
            await callback.answer("⏳ Действие по этой сделке уже выполняется...", show_alert=False)
            return
        try:
            await asyncio.to_thread(plbot.playerok_account.update_deal, clean_deal_id, target_status)
        except Exception as e:
            await callback.answer(f"❌ Ошибка: {safe_error(e, limit=180)}", show_alert=True)
            return

    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.do_action_text(success_text),
        reply_markup=templ.destroy_kb(),
        callback=callback,
    )


@router.callback_query(calls.ConfirmDealAction.filter())
async def callback_confirm_deal_action(callback: CallbackQuery, callback_data: calls.ConfirmDealAction, state: FSMContext):
    await _execute_deal_action(callback, state, callback_data.de_id, callback_data.do)


@router.callback_query(F.data == "refund_deal")
async def callback_refund_deal(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await _execute_deal_action(callback, state, data.get("deal_id"), "refund")


@router.callback_query(F.data == "complete_deal")
async def callback_complete_deal(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    await _execute_deal_action(callback, state, data.get("deal_id"), "complete")


# Старый обработчик удаления прокси - теперь используется новая система управления прокси
# См. tgbot/callback_handlers/proxy_management.py
# @router.callback_query(F.data == "clean_proxy")
# async def callback_clean_proxy(callback: CallbackQuery, state: FSMContext):
#     await state.set_state(None)
#     config = sett.get("config")
#     proxy = config["playerok"]["api"]["proxy"] = ""
#     sett.set("config", config)
#     await throw_float_message(
#         state=state, 
#         message=callback.message, 
#         text=templ.settings_account_float_text(f"✅ Прокси был <b>убран</b>"), 
#         reply_markup=templ.back_kb(calls.SettingsNavigation(to="account").pack())
#     )

@router.callback_query(F.data == "clean_tg_logging_chat_id")
async def callback_clean_tg_logging_chat_id(callback: CallbackQuery, state: FSMContext):
    await state.set_state(None)
    def _clear(cfg):
        cfg["playerok"]["tg_logging"]["chat_id"] = ""
        return cfg
    sett.edit("config", _clear)
    return await callback_settings_navigation(callback, calls.SettingsNavigation(to="notifications"), state)


@router.callback_query(F.data == "send_new_included_restore_items_keyphrases_file")
async def callback_send_new_included_restore_items_keyphrases_file(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.RestoreItemsStates.waiting_for_new_included_restore_items_keyphrases_file)
    await throw_float_message(
        state=state, 
        message=callback.message, 
        text=templ.settings_new_restore_included_float_text(f"📄 Отправьте <b>.txt</b> файл с <b>ключевыми фразами</b>, по одной записи в строке (для каждого товара указываются через запятую, например, \"samp аккаунт, со всеми данными\")"), 
        reply_markup=templ.back_kb(calls.IncludedRestoreItemsPagination(page=last_page).pack())
    )


@router.callback_query(F.data == "send_new_excluded_restore_items_keyphrases_file")
async def callback_send_new_excluded_restore_items_keyphrases_file(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.RestoreItemsStates.waiting_for_new_excluded_restore_items_keyphrases_file)
    await throw_float_message(
        state=state, 
        message=callback.message, 
        text=templ.settings_new_restore_excluded_float_text(f"📄 Отправьте <b>.txt</b> файл с <b>ключевыми фразами</b>, по одной записи в строке (для каждого товара указываются через запятую, например, \"samp аккаунт, со всеми данными\")"), 
        reply_markup=templ.back_kb(calls.ExcludedRestoreItemsPagination(page=last_page).pack())
    )


@router.callback_query(F.data == "add_new_custom_command")
async def callback_add_new_custom_command(callback: CallbackQuery, state: FSMContext):
    try:
        await state.set_state(None)
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        new_custom_command = data.get("new_custom_command")
        new_custom_command_answer = data.get("new_custom_command_answer")
        if not new_custom_command:
            raise Exception("❌ Новая пользовательская команда не была найдена, повторите процесс с самого начала")
        if not new_custom_command_answer:
            raise Exception("❌ Ответ на новую пользовательскую команду не был найден, повторите процесс с самого начала")

        def _add_cmd(cmds):
            cmds = cmds if isinstance(cmds, dict) else {}
            cmds[new_custom_command] = new_custom_command_answer.splitlines()
            return cmds

        sett.edit("custom_commands", _add_cmd)
        last_page = data.get("last_page", 0)

        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_new_comm_float_text(f"✅ <b>Пользовательская команда</b> <code>{esc(new_custom_command)}</code> была добавлена"),
            reply_markup=templ.back_kb(calls.CustomCommandsPagination(page=last_page).pack())
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_new_comm_float_text(e), 
            reply_markup=templ.back_kb(calls.CustomCommandsPagination(page=last_page).pack())
        )


@router.callback_query(F.data == "confirm_deleting_custom_command")
async def callback_confirm_deleting_custom_command(callback: CallbackQuery, state: FSMContext):
    try:
        await state.set_state(None)
        data = await state.get_data()
        custom_command = data.get("custom_command")
        if not custom_command:
            raise Exception("❌ Пользовательская команда не была найдена, повторите процесс с самого начала")
        
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_comm_page_float_text(f"🗑️ Подтвердите <b>удаление пользовательской команды</b> <code>{custom_command}</code>"), 
            reply_markup=templ.confirm_kb(confirm_cb="delete_custom_command", cancel_cb=calls.CustomCommandPage(command=custom_command).pack())
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_comm_page_float_text(e), 
            reply_markup=templ.back_kb(calls.CustomCommandsPagination(page=last_page).pack())
        )


@router.callback_query(F.data == "delete_custom_command")
async def callback_delete_custom_command(callback: CallbackQuery, state: FSMContext):
    try:
        await state.set_state(None)
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        custom_command = data.get("custom_command")
        if not custom_command:
            raise Exception("❌ Пользовательская команда не была найдена, повторите процесс с самого начала")

        def _del_cmd(cmds):
            cmds = cmds if isinstance(cmds, dict) else {}
            if custom_command not in cmds:
                raise Exception("❌ Пользовательская команда не была найдена")
            del cmds[custom_command]
            return cmds

        sett.edit("custom_commands", _del_cmd)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_comm_page_float_text(f"✅ <b>Пользовательская команда</b> <code>{esc(custom_command)}</code> была удалена"),
            reply_markup=templ.back_kb(calls.CustomCommandsPagination(page=last_page).pack())
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_comm_page_float_text(e), 
            reply_markup=templ.back_kb(calls.CustomCommandsPagination(page=last_page).pack())
        )


@router.callback_query(F.data == "use_default_multi_format")
async def callback_use_default_multi_format(callback: CallbackQuery, state: FSMContext):
    from ..handlers.states_delivs import show_new_multi_confirm

    await state.set_state(None)
    await state.update_data(new_auto_delivery_format=DEFAULT_MULTI_FORMAT)
    await show_new_multi_confirm(state, callback.message, callback)


@router.callback_query(F.data == "add_new_auto_delivery")
async def callback_add_new_auto_delivery(callback: CallbackQuery, state: FSMContext):
    with action_guard("deliv:add") as acquired:
        if not acquired:
            await callback.answer("⏳ Добавление уже выполняется...", show_alert=False)
            return
        try:
            await state.set_state(None)
            data = await state.get_data()
            last_page = data.get("last_page", 0)
            new_auto_delivery_keyphrases = data.get("new_auto_delivery_keyphrases")
            new_auto_delivery_kind = data.get("new_auto_delivery_kind") or AUTO_DELIVERY_KIND_STATIC
            new_auto_delivery_message = data.get("new_auto_delivery_message")
            new_auto_delivery_items = data.get("new_auto_delivery_items") or []
            if not new_auto_delivery_keyphrases:
                raise Exception("❌ Ключевые фразы авто-выдачи не были найдены, повторите процесс с самого начала")

            if new_auto_delivery_kind == AUTO_DELIVERY_KIND_MULTI:
                if not new_auto_delivery_items:
                    raise Exception("❌ Товары для мультивыдачи не были найдены, повторите процесс с самого начала")
                entry = {
                    "kind": AUTO_DELIVERY_KIND_MULTI,
                    "enabled": True,
                    "keyphrases": list(new_auto_delivery_keyphrases),
                    "items": list(new_auto_delivery_items),
                    "issued_total": 0,
                    "issued_current_batch": 0,
                    "format": data.get("new_auto_delivery_format") or DEFAULT_MULTI_FORMAT,
                }
                success_text = "✅ <b>Мультивыдача</b> была добавлена"
            else:
                if not new_auto_delivery_message:
                    raise Exception("❌ Сообщение авто-выдачи не было найдено, повторите процесс с самого начала")
                entry = {
                    "kind": AUTO_DELIVERY_KIND_STATIC,
                    "enabled": True,
                    "keyphrases": list(new_auto_delivery_keyphrases),
                    "message": str(new_auto_delivery_message).splitlines(),
                }
                success_text = "✅ <b>Обычная авто-выдача</b> была добавлена"

            def _append_delivery(current_raw):
                auto_deliveries = normalize_auto_deliveries(current_raw or [])
                if entry["kind"] == AUTO_DELIVERY_KIND_MULTI:
                    conflict = find_multi_delivery_conflict(auto_deliveries, entry["keyphrases"])
                    if conflict is not None:
                        _, (new_p, old_p) = conflict
                        raise Exception(
                            f"❌ На один товар может быть только одна активная мультивыдача.\n"
                            f"Фраза <code>{esc(new_p)}</code> пересекается с уже включённой мультивыдачей "
                            f"(<code>{esc(old_p)}</code>)."
                        )
                auto_deliveries.append(entry)
                return auto_deliveries

            sett.edit("auto_deliveries", _append_delivery)
            await state.update_data(
                new_auto_delivery_keyphrases=None,
                new_auto_delivery_message=None,
                new_auto_delivery_items=None,
            )

            await throw_float_message(
                state=state,
                message=callback.message,
                text=templ.settings_new_deliv_float_text(success_text),
                reply_markup=templ.back_kb(calls.AutoDeliveriesPagination(page=last_page).pack()),
                callback=callback,
            )
        except Exception as e:
            data = await state.get_data()
            last_page = data.get("last_page", 0)
            await throw_float_message(
                state=state,
                message=callback.message,
                text=templ.settings_new_deliv_float_text(e),
                reply_markup=templ.back_kb(calls.AutoDeliveriesPagination(page=last_page).pack()),
                callback=callback,
            )


@router.callback_query(F.data == "switch_auto_delivery_enabled")
async def callback_switch_auto_delivery_enabled(callback: CallbackQuery, state: FSMContext):
    try:
        data = await state.get_data()
        auto_delivery_index = data.get("auto_delivery_index")
        if auto_delivery_index is None:
            raise Exception("❌ Авто-выдача не была найдена")

        def _toggle(current_raw):
            auto_deliveries = normalize_auto_deliveries(current_raw or [])
            if auto_delivery_index < 0 or auto_delivery_index >= len(auto_deliveries):
                raise Exception("❌ Авто-выдача не была найдена")
            auto_delivery = auto_deliveries[auto_delivery_index]
            new_enabled = not auto_delivery.get("enabled", True)
            if new_enabled and auto_delivery.get("kind") == AUTO_DELIVERY_KIND_MULTI:
                conflict = find_multi_delivery_conflict(
                    auto_deliveries,
                    auto_delivery.get("keyphrases", []),
                    exclude_index=auto_delivery_index,
                )
                if conflict is not None:
                    _, (new_p, old_p) = conflict
                    raise Exception(
                        f"❌ Нельзя включить: фраза <code>{esc(new_p)}</code> пересекается "
                        f"с другой активной мультивыдачей (<code>{esc(old_p)}</code>)."
                    )
            auto_delivery["enabled"] = new_enabled
            return auto_deliveries

        sett.edit("auto_deliveries", _toggle)

        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_deliv_page_text(auto_delivery_index),
            reply_markup=templ.settings_deliv_page_kb(auto_delivery_index, last_page),
            callback=callback,
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_deliv_page_float_text(e),
            reply_markup=templ.back_kb(calls.AutoDeliveriesPagination(page=last_page).pack()),
            callback=callback,
        )



@router.callback_query(F.data == "confirm_deleting_auto_delivery")
async def callback_confirm_deleting_auto_delivery(callback: CallbackQuery, state: FSMContext):
    try:
        await state.set_state(None)
        data = await state.get_data()
        auto_delivery_index = data.get("auto_delivery_index")
        if auto_delivery_index is None:
            raise Exception("❌ Авто-выдача не была найдена, повторите процесс с самого начала")

        auto_deliveries = normalize_auto_deliveries(sett.get("auto_deliveries") or [])
        if auto_delivery_index < 0 or auto_delivery_index >= len(auto_deliveries):
            raise Exception("❌ Авто-выдача не была найдена")
        auto_delivery_keyphrases = "</code>, <code>".join(auto_deliveries[auto_delivery_index].get("keyphrases", [])) or "❌ Не задано"
       
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_deliv_page_float_text(f"🗑️ Подтвердите <b>удаление пользовательской авто-выдачи</b> для ключевых фраз <code>{auto_delivery_keyphrases}</code>"), 
            reply_markup=templ.confirm_kb(confirm_cb="delete_auto_delivery", cancel_cb=calls.AutoDeliveryPage(index=auto_delivery_index).pack())
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_deliv_page_float_text(e), 
            reply_markup=templ.back_kb(calls.AutoDeliveriesPagination(page=last_page).pack())
        )


@router.callback_query(F.data == "delete_auto_delivery")
async def callback_delete_auto_delivery(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    auto_delivery_index = data.get("auto_delivery_index")
    with action_guard(f"deliv:del:{auto_delivery_index}") as acquired:
        if not acquired:
            await callback.answer("⏳ Удаление уже выполняется...", show_alert=False)
            return
        try:
            await state.set_state(None)
            if auto_delivery_index is None:
                raise Exception("❌ Авто-выдача не была найдена, повторите процесс с самого начала")

            removed_images_box: list[str] = []

            def _remove_delivery(current_raw):
                auto_deliveries = normalize_auto_deliveries(current_raw or [])
                if auto_delivery_index < 0 or auto_delivery_index >= len(auto_deliveries):
                    raise Exception("❌ Авто-выдача не была найдена")
                removed_images_box.extend(auto_deliveries[auto_delivery_index].get("images") or [])
                del auto_deliveries[auto_delivery_index]
                return auto_deliveries

            updated_deliveries = sett.edit("auto_deliveries", _remove_delivery)
            try:
                from plbot.playerokbot import get_playerok_bot
                plbot = get_playerok_bot()
                if plbot is not None:
                    plbot.auto_deliveries = copy.deepcopy(updated_deliveries)
            except Exception:
                pass
            if removed_images_box:
                from core.chat_images import delete_images
                delete_images(removed_images_box)
            last_page = data.get("last_page", 0)

            await throw_float_message(
                state=state,
                message=callback.message,
                text=templ.settings_deliv_page_float_text(f"✅ <b>Авто-выдача</b> была удалена"),
                reply_markup=templ.back_kb(calls.AutoDeliveriesPagination(page=last_page).pack()),
                callback=callback,
            )
        except Exception as e:
            data = await state.get_data()
            last_page = data.get("last_page", 0)
            await throw_float_message(
                state=state,
                message=callback.message,
                text=templ.settings_deliv_page_float_text(e),
                reply_markup=templ.back_kb(calls.AutoDeliveriesPagination(page=last_page).pack()),
                callback=callback,
            )



@router.callback_query(F.data == "reload_plugin")
async def callback_reload_plugin(callback: CallbackQuery, state: FSMContext):
    from core.plugins import reload_plugin
    try:
        await state.set_state(None)
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        plugin_uuid = data.get("plugin_uuid")
        if not plugin_uuid:
            raise Exception("❌ UUID плагина не был найден, повторите процесс с самого начала")
        
        await reload_plugin(plugin_uuid)
        return await callback_plugin_page(callback, calls.PluginPage(uuid=plugin_uuid), state)
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.plugin_page_float_text(e), 
            reply_markup=templ.back_kb(calls.PluginsPagination(page=last_page).pack())
        )



@router.callback_query(calls.DeleteIncludedRaiseItem.filter())
async def callback_delete_included_raise_item(callback: CallbackQuery, callback_data: calls.DeleteIncludedRaiseItem, state: FSMContext):
    try:
        await state.set_state(None)
        index = callback_data.index
        if index is None:
            raise Exception("❌ Включенный товар не был найден, повторите процесс с самого начала")
        
        def _rm(items):
            items = items if isinstance(items, dict) else {"included": [], "excluded": []}
            items.setdefault("included", []).pop(index)
            return items
        sett.edit("auto_raise_items", _rm)

        data = await state.get_data()
        last_page = data.get("last_page", 0)
        return await callback_included_raise_items_pagination(callback, calls.IncludedRaiseItemsPagination(page=last_page), state)
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_raise_included_float_text(e), 
            reply_markup=templ.back_kb(calls.IncludedRaiseItemsPagination(page=last_page).pack())
        )


@router.callback_query(calls.DeleteExcludedRaiseItem.filter())
async def callback_delete_excluded_raise_item(callback: CallbackQuery, callback_data: calls.DeleteExcludedRaiseItem, state: FSMContext):
    try:
        await state.set_state(None)
        index = callback_data.index
        if index is None:
            raise Exception("❌ Исключенный товар не был найден, повторите процесс с самого начала")
        
        def _rm(items):
            items = items if isinstance(items, dict) else {"included": [], "excluded": []}
            items.setdefault("excluded", []).pop(index)
            return items
        sett.edit("auto_raise_items", _rm)

        data = await state.get_data()
        last_page = data.get("last_page", 0)
        return await callback_excluded_raise_items_pagination(callback, calls.ExcludedRaiseItemsPagination(page=last_page), state)
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state, 
            message=callback.message, 
            text=templ.settings_raise_excluded_float_text(e), 
            reply_markup=templ.back_kb(calls.ExcludedRaiseItemsPagination(page=last_page).pack())
        )


@router.callback_query(F.data == "send_new_included_raise_items_keyphrases_file")
async def callback_send_new_included_raise_items_keyphrases_file(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.RaiseItemsStates.waiting_for_new_included_raise_items_keyphrases_file)
    await throw_float_message(
        state=state, 
        message=callback.message, 
        text=templ.settings_new_raise_included_float_text(f"📄 Отправьте <b>.txt</b> файл с <b>ключевыми фразами</b>, по одной записи в строке (для каждого товара указываются через запятую, например, \"samp аккаунт, со всеми данными\")"), 
        reply_markup=templ.back_kb(calls.IncludedRaiseItemsPagination(page=last_page).pack())
    )


@router.callback_query(F.data == "send_new_excluded_raise_items_keyphrases_file")
async def callback_send_new_excluded_raise_items_keyphrases_file(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.RaiseItemsStates.waiting_for_new_excluded_raise_items_keyphrases_file)
    await throw_float_message(
        state=state, 
        message=callback.message, 
        text=templ.settings_new_raise_excluded_float_text(f"📄 Отправьте <b>.txt</b> файл с <b>ключевыми фразами</b>, по одной записи в строке (для каждого товара указываются через запятую, например, \"samp аккаунт, со всеми данными\")"), 
        reply_markup=templ.back_kb(calls.ExcludedRaiseItemsPagination(page=last_page).pack())
    )



@router.callback_query(F.data == "add_included_raise_item")
async def callback_add_included_raise_item(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.RaiseItemsStates.waiting_for_new_included_raise_item_keyphrases)
    await throw_float_message(
        state=state, 
        message=callback.message, 
        text=templ.settings_new_raise_included_float_text(f"✏️ Введите <b>ключевые фразы</b> для товара через запятую (например, \"samp аккаунт, со всеми данными\") ↓"), 
        reply_markup=templ.back_kb(calls.IncludedRaiseItemsPagination(page=last_page).pack())
    )


@router.callback_query(F.data == "add_included_raise_items_from_file")
async def callback_add_included_raise_items_from_file(callback: CallbackQuery, state: FSMContext):
    return await callback_send_new_included_raise_items_keyphrases_file(callback, state)


@router.callback_query(F.data == "add_excluded_raise_item")
async def callback_add_excluded_raise_item(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.RaiseItemsStates.waiting_for_new_excluded_raise_item_keyphrases)
    await throw_float_message(
        state=state, 
        message=callback.message, 
        text=templ.settings_new_raise_excluded_float_text(f"✏️ Введите <b>ключевые фразы</b> для товара через запятую (например, \"samp аккаунт, со всеми данными\") ↓"), 
        reply_markup=templ.back_kb(calls.ExcludedRaiseItemsPagination(page=last_page).pack())
    )


@router.callback_query(F.data == "add_excluded_raise_items_from_file")
async def callback_add_excluded_raise_items_from_file(callback: CallbackQuery, state: FSMContext):
    return await callback_send_new_excluded_raise_items_keyphrases_file(callback, state)


@router.callback_query(calls.DeleteIncludedAutoCompleteItem.filter())
async def callback_delete_included_auto_complete_item(callback: CallbackQuery, callback_data: calls.DeleteIncludedAutoCompleteItem, state: FSMContext):
    try:
        await state.set_state(None)
        index = callback_data.index
        if index is None:
            raise Exception("❌ Включённый лот не был найден, повторите процесс с самого начала")

        def _rm(items):
            items = items if isinstance(items, dict) else {"included": [], "excluded": []}
            items.setdefault("included", []).pop(index)
            return items
        sett.edit("auto_complete_items", _rm)

        data = await state.get_data()
        last_page = data.get("last_page", 0)
        return await callback_included_auto_complete_items_pagination(
            callback,
            calls.IncludedAutoCompleteItemsPagination(page=last_page),
            state,
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_auto_complete_included_float_text(e),
            reply_markup=templ.back_kb(calls.IncludedAutoCompleteItemsPagination(page=last_page).pack()),
        )


@router.callback_query(calls.DeleteExcludedAutoCompleteItem.filter())
async def callback_delete_excluded_auto_complete_item(callback: CallbackQuery, callback_data: calls.DeleteExcludedAutoCompleteItem, state: FSMContext):
    try:
        await state.set_state(None)
        index = callback_data.index
        if index is None:
            raise Exception("❌ Исключённый лот не был найден, повторите процесс с самого начала")

        def _rm(items):
            items = items if isinstance(items, dict) else {"included": [], "excluded": []}
            items.setdefault("excluded", []).pop(index)
            return items
        sett.edit("auto_complete_items", _rm)

        data = await state.get_data()
        last_page = data.get("last_page", 0)
        return await callback_excluded_auto_complete_items_pagination(
            callback,
            calls.ExcludedAutoCompleteItemsPagination(page=last_page),
            state,
        )
    except Exception as e:
        data = await state.get_data()
        last_page = data.get("last_page", 0)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.settings_auto_complete_excluded_float_text(e),
            reply_markup=templ.back_kb(calls.ExcludedAutoCompleteItemsPagination(page=last_page).pack()),
        )


@router.callback_query(F.data == "send_new_included_auto_complete_items_keyphrases_file")
async def callback_send_new_included_auto_complete_items_keyphrases_file(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.AutoCompleteDealsStates.waiting_for_new_included_auto_complete_items_keyphrases_file)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.settings_new_auto_complete_included_float_text(
            "📄 Отправьте <b>.txt</b> файл с <b>ключевыми фразами</b>, по одной записи в строке (например: samp аккаунт, со всеми данными)"
        ),
        reply_markup=templ.back_kb(calls.IncludedAutoCompleteItemsPagination(page=last_page).pack()),
    )


@router.callback_query(F.data == "add_included_auto_complete_item")
async def callback_add_included_auto_complete_item(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.AutoCompleteDealsStates.waiting_for_new_included_auto_complete_item_keyphrases)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.settings_new_auto_complete_included_float_text(
            "✏️ Введите <b>ключевые фразы</b> для лота через запятую (например: samp аккаунт, со всеми данными) ↓"
        ),
        reply_markup=templ.back_kb(calls.IncludedAutoCompleteItemsPagination(page=last_page).pack()),
    )


@router.callback_query(F.data == "add_included_auto_complete_items_from_file")
async def callback_add_included_auto_complete_items_from_file(callback: CallbackQuery, state: FSMContext):
    return await callback_send_new_included_auto_complete_items_keyphrases_file(callback, state)


@router.callback_query(F.data == "send_new_excluded_auto_complete_items_keyphrases_file")
async def callback_send_new_excluded_auto_complete_items_keyphrases_file(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.AutoCompleteDealsStates.waiting_for_new_excluded_auto_complete_items_keyphrases_file)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.settings_new_auto_complete_excluded_float_text(
            "📄 Отправьте <b>.txt</b> файл с <b>ключевыми фразами</b>, по одной записи в строке (например: samp аккаунт, со всеми данными)"
        ),
        reply_markup=templ.back_kb(calls.ExcludedAutoCompleteItemsPagination(page=last_page).pack()),
    )


@router.callback_query(F.data == "add_excluded_auto_complete_item")
async def callback_add_excluded_auto_complete_item(callback: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    last_page = data.get("last_page", 0)
    await state.set_state(states.AutoCompleteDealsStates.waiting_for_new_excluded_auto_complete_item_keyphrases)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.settings_new_auto_complete_excluded_float_text(
            "✏️ Введите <b>ключевые фразы</b> для лота через запятую (например: samp аккаунт, со всеми данными) ↓"
        ),
        reply_markup=templ.back_kb(calls.ExcludedAutoCompleteItemsPagination(page=last_page).pack()),
    )


@router.callback_query(F.data == "add_excluded_auto_complete_items_from_file")
async def callback_add_excluded_auto_complete_items_from_file(callback: CallbackQuery, state: FSMContext):
    return await callback_send_new_excluded_auto_complete_items_keyphrases_file(callback, state)


@router.callback_query(calls.DeliveryRetryAction.filter())
async def callback_delivery_retry_action(
    callback: CallbackQuery,
    callback_data: calls.DeliveryRetryAction,
    state: FSMContext,
):
    from plbot.delivery_history import STATUS_SENT, get_record
    from plbot.playerokbot import get_playerok_bot

    rec_id = int(callback_data.rec_id)
    action = str(callback_data.action or "")
    history_page = int(callback_data.page)

    if action == "manual":
        record = get_record(rec_id)
        if not record:
            await callback.answer("❌ Запись выдачи не найдена", show_alert=True)
            return
        if record.get("status") == STATUS_SENT:
            await callback.answer("✅ Этот заказ уже отмечен как выданный", show_alert=True)
            return
        if not record.get("chat_id"):
            await callback.answer("❌ Неизвестен чат покупателя для этой записи", show_alert=True)
            return

        await state.set_state(states.ActionsStates.waiting_for_manual_delivery)
        await state.update_data(manual_delivery_rec_id=rec_id, manual_delivery_page=history_page)

        is_multi = record.get("kind") == AUTO_DELIVERY_KIND_MULTI
        fmt_hint = (
            "Отправьте <b>строку товара</b> (ключ / данные аккаунта) — бот автоматически подставит её в шаблон мультивыдачи и отправит покупателю."
            if is_multi and record.get("delivery_format")
            else "Отправьте <b>текст выдачи</b> — бот сразу отправит его покупателю в чат."
        )
        back_cb = (
            calls.DeliveryHistoryRecord(rec_id=rec_id, page=history_page).pack()
            if history_page >= 0
            else "destroy"
        )
        await throw_float_message(
            state=state,
            message=callback.message,
            callback=callback,
            text=templ.do_action_text(
                f"📦 <b>Ручная довыдача</b> (запись #{rec_id})\n\n"
                f"👤 <b>Покупатель:</b> {esc(record.get('buyer') or '—')}\n"
                f"🏷 <b>Товар:</b> {esc(record.get('item_name') or '—')}\n\n"
                f"{fmt_hint}"
            ),
            reply_markup=templ.back_kb(back_cb) if history_page >= 0 else templ.destroy_kb(),
        )
        return

    if action != "retry":
        await callback.answer("❌ Неизвестное действие", show_alert=True)
        return

    with action_guard(f"dlv:retry:{rec_id}") as acquired:
        if not acquired:
            await callback.answer("⏳ Повторная выдача уже выполняется...", show_alert=False)
            return

        plbot = get_playerok_bot()
        if not plbot or not getattr(plbot, "is_connected", False) or getattr(plbot, "account", None) is None:
            await callback.answer("❌ Playerok аккаунт не подключён", show_alert=True)
            return

        await callback.answer("🔁 Проверяю чат и отправляю выдачу...")
        try:
            result = await asyncio.to_thread(plbot.retry_delivery_record, rec_id)
        except Exception as e:
            await callback.message.answer(
                f"❌ <b>Ошибка повторной выдачи:</b> <code>{esc(safe_error(e))}</code>",
                parse_mode="HTML",
                reply_markup=templ.destroy_kb(),
            )
            return

        if not result.get("ok"):
            err = esc(safe_error(result.get("error") or "Не удалось отправить сообщение"))
            await callback.message.answer(
                f"❌ <b>Не удалось повторить выдачу #{rec_id}</b>\n\n<blockquote>{err}</blockquote>",
                parse_mode="HTML",
                reply_markup=templ.destroy_kb(),
            )
            return

        rec = result.get("record") or {}
        if result.get("already_sent"):
            status_line = "ℹ️ <b>Этот заказ уже был успешно выдан ранее.</b>"
        elif result.get("already_in_chat"):
            status_line = (
                "✅ <b>Выдача уже есть в чате покупателя!</b>\n"
                "<i>Дубль не отправлен — статус записи обновлён на «Отправлено».</i>"
            )
        else:
            status_line = "✅ <b>Повторная выдача успешно отправлена покупателю!</b>"

        text = (
            f"{status_line}\n\n"
            f"👤 <b>Покупатель:</b> {esc(rec.get('buyer') or '—')}\n"
            f"📦 <b>Товар:</b> {esc(rec.get('item_name') or '—')}"
        )
        if rec.get("deal_id"):
            text += "\n\n👇 Теперь можно подтвердить сделку в 1 клик:"
        done_kb = templ.delivery_done_kb(
            deal_id=rec.get("deal_id"),
            username=rec.get("buyer"),
            chat_id=rec.get("chat_id"),
            back_history_page=history_page,
        )
        if history_page >= 0:
            await throw_float_message(
                state=state,
                message=callback.message,
                text=text,
                reply_markup=done_kb,
            )
        else:
            try:
                await callback.message.edit_reply_markup(reply_markup=done_kb)
            except TelegramAPIError:
                pass
            await callback.message.answer(text, parse_mode="HTML", reply_markup=done_kb)
