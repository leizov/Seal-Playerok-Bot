"""
Callback handlers для управления прокси.
"""

import asyncio
from aiogram import F, Router
from aiogram.types import CallbackQuery, Message
from aiogram.fsm.context import FSMContext
from logging import getLogger

from settings import Settings as sett
from core.proxy_utils import validate_proxy, normalize_proxy, check_proxy, format_proxy_display
from core.text import display_proxy, esc, safe_error

from .. import templates as templ
from .. import callback_datas as calls
from .. import states
from ..helpful import action_guard, throw_float_message


logger = getLogger("tgbot.proxy")
router = Router()


@router.callback_query(calls.ProxyListPagination.filter())
async def callback_proxy_list(callback: CallbackQuery, callback_data: calls.ProxyListPagination):
    """Отображение списка прокси с пагинацией."""
    page = callback_data.page
    text = templ.settings_proxy_list_text(page=page)
    kb = templ.settings_proxy_list_kb(page=page)

    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(calls.ProxyPage.filter())
async def callback_proxy_page(callback: CallbackQuery, callback_data: calls.ProxyPage):
    """Отображение страницы конкретного прокси."""
    proxy_id = callback_data.proxy_id
    text = templ.settings_proxy_page_text(proxy_id=proxy_id)
    kb = templ.settings_proxy_page_kb(proxy_id=proxy_id)

    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
    await callback.answer()


@router.callback_query(F.data == "enter_new_proxy")
async def callback_enter_new_proxy(callback: CallbackQuery, state: FSMContext):
    """Активирует режим ввода нового прокси."""
    await state.set_state(states.SettingsStates.waiting_for_new_proxy)

    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.settings_proxy_float_text(
            "🌐 Введите новый прокси (IPv4, домен или IPv6) в одном из форматов:\n\n"
            "<b>HTTP/HTTPS:</b>\n"
            "· <code>host:port:user:password</code>\n"
            "· <code>user:password@host:port</code>\n"
            "· <code>host:port</code> (без авторизации)\n\n"
            "<b>SOCKS5 / SOCKS5h:</b>\n"
            "· <code>socks5://user:password@host:port</code>\n"
            "· <code>socks5h://user:password@host:port</code>\n"
            "· <code>socks5://host:port</code> (без авторизации)\n\n"
            "<b>Примеры:</b>\n"
            "HTTP: <code>proxy.example.com:8080:user:pass</code>\n"
            "IPv6: <code>user:pass@[2001:db8::1]:8080</code>\n"
            "SOCKS5: <code>socks5h://user:pass@91.221.39.249:63880</code>"
        ),
        reply_markup=templ.back_kb(calls.ProxyListPagination(page=0).pack())
    )
    await callback.answer()


@router.message(states.SettingsStates.waiting_for_new_proxy, F.text)
async def handler_add_new_proxy(message: Message, state: FSMContext):
    """Обработчик добавления нового прокси с проверкой."""
    await state.set_state(None)
    proxy_input = message.text.strip()

    try:
        # Валидация формата
        validate_proxy(proxy_input)

        # Нормализация
        normalized_proxy = normalize_proxy(proxy_input)

        # Проверка на дубликат
        proxy_list = sett.get("proxy_list") or {}
        if normalized_proxy in proxy_list.values():
            raise ValueError("❌ Такой прокси уже добавлен в список")

        # Отправляем сообщение о проверке
        checking_msg = await message.answer("🔄 Проверяю прокси, подождите...")

        # Проверка работоспособности без блокировки Telegram event loop
        is_working = await asyncio.to_thread(check_proxy, normalized_proxy, timeout=10)

        try:
            await checking_msg.delete()
        except Exception:
            pass

        # Добавляем прокси в список транзакционно
        new_id_box: dict[str, int] = {}

        def _add_proxy(current_list):
            plist = current_list if isinstance(current_list, dict) else {}
            if normalized_proxy in plist.values():
                raise ValueError("❌ Такой прокси уже добавлен в список")
            max_id = max([int(k) for k in plist.keys() if str(k).isdigit()], default=0)
            nid = max_id + 1
            plist[str(nid)] = normalized_proxy
            new_id_box["id"] = nid
            return plist

        sett.edit("proxy_list", _add_proxy)
        new_id = new_id_box["id"]

        # Формируем сообщение
        status_emoji = "✅" if is_working else "⚠️"
        status_text = "работает и добавлен" if is_working else "добавлен, но не прошёл проверку"
        is_socks = normalized_proxy.lower().startswith(("socks5://", "socks5h://", "socks4://"))

        display = format_proxy_display(normalized_proxy)

        result_text = (
            f"{status_emoji} <b>Прокси {status_text}</b>\n\n"
            f"<b>Адрес:</b> <code>{esc(display)}</code>\n"
            f"<b>ID:</b> {new_id}\n"
            f"<b>Тип:</b> {'SOCKS' if is_socks else 'HTTP/HTTPS'}\n\n"
        )

        if is_socks:
            result_text += "<i>⚠️ SOCKS прокси могут работать менее стабильно с Playerok. Рекомендуется HTTP/HTTPS.</i>\n\n"

        if not is_working:
            result_text += "<i>Прокси может работать медленно или иметь проблемы.\nБот попытается использовать его при активации.</i>"
        else:
            result_text += "<i>Нажмите на прокси в списке, чтобы активировать его.</i>"

        await throw_float_message(
            state=state,
            message=message,
            text=templ.settings_proxy_float_text(result_text),
            reply_markup=templ.back_kb(calls.ProxyListPagination(page=0).pack())
        )

        logger.info(f"Добавлен новый прокси ID:{new_id} ({display_proxy(normalized_proxy)}), работает: {is_working}")

    except ValueError as e:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.settings_proxy_float_text(esc(safe_error(e))),
            reply_markup=templ.back_kb(calls.ProxyListPagination(page=0).pack())
        )
    except Exception as e:
        logger.error(f"Ошибка при добавлении прокси: {safe_error(e)}", exc_info=True)
        await throw_float_message(
            state=state,
            message=message,
            text=templ.settings_proxy_float_text(f"❌ Произошла ошибка: {esc(safe_error(e))}"),
            reply_markup=templ.back_kb(calls.ProxyListPagination(page=0).pack())
        )


@router.callback_query(F.data.startswith("activate_proxy:"))
async def callback_activate_proxy(callback: CallbackQuery):
    """Активирует выбранный прокси с проверкой."""
    proxy_id = int(callback.data.split(":")[1])

    with action_guard(f"proxy:activate:{proxy_id}") as acquired:
        if not acquired:
            await callback.answer("⏳ Проверка прокси уже выполняется...", show_alert=False)
            return

        proxy_list = sett.get("proxy_list") or {}
        proxy_str = proxy_list.get(str(proxy_id))

        if not proxy_str:
            await callback.answer("❌ Прокси не найден", show_alert=True)
            return

        checking_msg = await callback.message.answer("🔄 Проверяю прокси перед активацией...")

        is_working = await asyncio.to_thread(check_proxy, proxy_str, timeout=10)

        try:
            await checking_msg.delete()
        except Exception:
            pass

        if is_working:
            old_proxy_box: dict[str, str] = {}

            def _set_proxy(cfg):
                old_proxy_box["old"] = str(cfg["playerok"]["api"].get("proxy") or "")
                cfg["playerok"]["api"]["proxy"] = proxy_str
                return cfg

            sett.edit("config", _set_proxy)
            logger.info(
                f"[ACTIVATE] Прокси ID:{proxy_id} сохранён: "
                f"{display_proxy(old_proxy_box.get('old', ''))} -> {display_proxy(proxy_str)}"
            )

            display = format_proxy_display(proxy_str)
            await callback.answer(
                f"✅ Прокси сохранён: {display}\n\n"
                f"Подключение обновится автоматически (или используйте /restart).",
                show_alert=True
            )
            logger.info(f"Активирован прокси ID:{proxy_id}")
        else:
            await callback.answer(
                "⚠️ Прокси не прошёл проверку!\n\nВы можете попробовать активировать его позже или использовать другой прокси.",
                show_alert=True
            )

        text = templ.settings_proxy_page_text(proxy_id=proxy_id)
        kb = templ.settings_proxy_page_kb(proxy_id=proxy_id)
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("deactivate_proxy:"))
async def callback_deactivate_proxy(callback: CallbackQuery):
    """Деактивирует текущий прокси."""
    proxy_id = int(callback.data.split(":")[1])

    old_proxy_box: dict[str, str] = {}

    def _clear_proxy(cfg):
        old_proxy_box["old"] = str(cfg["playerok"]["api"].get("proxy") or "")
        cfg["playerok"]["api"]["proxy"] = ""
        return cfg

    sett.edit("config", _clear_proxy)
    logger.info(f"[DEACTIVATE] Деактивация прокси ID:{proxy_id} ({display_proxy(old_proxy_box.get('old', ''))})")

    await callback.answer(
        "✅ Прокси деактивирован\n\n"
        "Подключение обновится автоматически (или используйте /restart).",
        show_alert=True
    )

    text = templ.settings_proxy_list_text(page=0)
    kb = templ.settings_proxy_list_kb(page=0)
    await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")


@router.callback_query(F.data.startswith("check_proxy:"))
async def callback_check_proxy(callback: CallbackQuery):
    """Проверяет работоспособность прокси."""
    proxy_id = int(callback.data.split(":")[1])

    with action_guard(f"proxy:check:{proxy_id}") as acquired:
        if not acquired:
            await callback.answer("⏳ Проверка уже идёт...", show_alert=False)
            return

        proxy_list = sett.get("proxy_list") or {}
        proxy_str = proxy_list.get(str(proxy_id))

        if not proxy_str:
            await callback.answer("❌ Прокси не найден", show_alert=True)
            return

        # Отправляем сообщение о проверке
        checking_msg = await callback.message.answer("🔄 Проверяю прокси...")

        # Проверка работоспособности без блокировки event loop
        is_working = await asyncio.to_thread(check_proxy, proxy_str, timeout=10)

        try:
            await checking_msg.delete()
        except Exception:
            pass

        if is_working:
            await callback.answer("✅ Прокси работает!", show_alert=True)
        else:
            await callback.answer("❌ Прокси не работает или не отвечает", show_alert=True)


@router.callback_query(F.data.startswith("delete_proxy:"))
async def callback_delete_proxy(callback: CallbackQuery):
    """Удаляет прокси из списка."""
    proxy_id = int(callback.data.split(":")[1])

    with action_guard(f"proxy:delete:{proxy_id}") as acquired:
        if not acquired:
            await callback.answer("⏳ Уже выполняется...", show_alert=False)
            return

        config = sett.get("config")
        current_proxy = config["playerok"]["api"]["proxy"]

        removed_box: dict[str, str | None] = {"proxy": None, "active_err": None}

        def _delete_proxy(current_list):
            plist = current_list if isinstance(current_list, dict) else {}
            p_str = plist.get(str(proxy_id))
            if not p_str:
                return plist
            if p_str == current_proxy:
                removed_box["active_err"] = "1"
                return plist
            removed_box["proxy"] = p_str
            del plist[str(proxy_id)]
            return plist

        sett.edit("proxy_list", _delete_proxy)

        if removed_box["active_err"]:
            await callback.answer("❌ Нельзя удалить активный прокси! Сначала деактивируйте его.", show_alert=True)
            return
        if not removed_box["proxy"]:
            await callback.answer("❌ Прокси не найден", show_alert=True)
            return

        display = format_proxy_display(removed_box["proxy"])
        await callback.answer(f"✅ Прокси удалён: {display}", show_alert=True)

        logger.info(f"Удалён прокси ID:{proxy_id}")

        # Возвращаемся к списку
        text = templ.settings_proxy_list_text(page=0)
        kb = templ.settings_proxy_list_kb(page=0)
        await callback.message.edit_text(text, reply_markup=kb, parse_mode="HTML")
