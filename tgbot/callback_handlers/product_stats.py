"""
Статистика по товарам: список товаров (поиск, сортировка), карточка товара,
продолжение загрузки истории. Графики — в charts.py.
"""
from logging import getLogger

from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from plbot import product_stats as ps

from .. import callback_datas as calls
from .. import states
from .. import templates as templ
from ..helpful import get_playerok_bot, throw_float_message


router = Router()
logger = getLogger("seal.telegram.product_stats")

SORT_KEY = "prst_sort"
QUERY_KEY = "prst_query"


async def _filters(state: FSMContext) -> tuple[str, str]:
    data = await state.get_data()
    sort = data.get(SORT_KEY) if data.get(SORT_KEY) in ps.SORTS else "count"
    return sort, str(data.get(QUERY_KEY) or "")


async def show_products(state: FSMContext, message, page: int = 0, callback: CallbackQuery | None = None,
                        notice: str | None = None):
    sort, query = await _filters(state)
    rows = ps.list_products(sort, query)
    total_pages = max(1, -(-len(rows) // templ.PRODUCTS_PER_PAGE))
    page = min(max(page, 0), total_pages - 1)
    await throw_float_message(
        state=state,
        message=message,
        text=templ.product_stats_text(rows, page, sort, query, notice=notice),
        reply_markup=templ.product_stats_kb(rows, page, sort, query),
        callback=callback,
    )


@router.callback_query(calls.ProductStatsAction.filter())
async def callback_product_stats(callback: CallbackQuery, callback_data: calls.ProductStatsAction, state: FSMContext):
    action = callback_data.action
    page = callback_data.page

    if action == "noop":
        await callback.answer()
        return

    if action == "list":
        await state.set_state(None)
        await show_products(state, callback.message, page, callback)
        return

    if action == "sort":
        sort, _ = await _filters(state)
        next_sort = ps.SORTS[(ps.SORTS.index(sort) + 1) % len(ps.SORTS)]
        await state.update_data(**{SORT_KEY: next_sort})
        await show_products(state, callback.message, 0, callback)
        return

    if action == "clear":
        await state.update_data(**{QUERY_KEY: ""})
        await show_products(state, callback.message, 0, callback)
        return

    if action == "search":
        await state.set_state(states.ProductStatsStates.waiting_for_query)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.product_search_text(),
            reply_markup=templ.product_search_kb(),
            callback=callback,
        )
        return

    if action == "history":
        plbot = get_playerok_bot()
        if plbot is None or not getattr(plbot, "is_connected", False) or getattr(plbot, "account", None) is None:
            await callback.answer("❌ Нет подключения к Playerok — загрузка продолжится после подключения",
                                  show_alert=True)
            return
        if ps.history_import_running():
            await callback.answer("⏳ Загрузка уже идёт")
        elif plbot.start_product_history_import():
            await callback.answer("🔁 Продолжаю загрузку истории — ход загрузки виден в логе бота")
        else:
            await callback.answer("ℹ️ История уже загружена", show_alert=True)
        await show_products(state, callback.message, page)
        return

    if action == "reimport":
        plbot = get_playerok_bot()
        if plbot is None or not getattr(plbot, "is_connected", False) or getattr(plbot, "account", None) is None:
            await callback.answer("❌ Нет подключения к Playerok — пересчёт недоступен", show_alert=True)
            return
        if ps.history_import_running():
            await callback.answer("⏳ Загрузка истории уже идёт", show_alert=True)
            return
        if ps.reset_history_for_reimport() and plbot.start_product_history_import():
            await callback.answer("🔄 Запустил пересчёт истории продаж с учётом комиссии Playerok!", show_alert=True)
        else:
            await callback.answer("❌ Не удалось запустить пересчёт истории", show_alert=True)
        await show_products(state, callback.message, 0)
        return

    if action == "open":
        summary = ps.product_summary(callback_data.pid)
        if summary is None:
            await callback.answer(templ.product_missing_text(), show_alert=True)
            await show_products(state, callback.message, page)
            return
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.product_card_text(summary),
            reply_markup=templ.product_card_kb(summary["id"], page),
            callback=callback,
        )
        return

    await callback.answer("❌ Неизвестное действие", show_alert=True)
