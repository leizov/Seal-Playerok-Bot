"""Поиск товара в статистике по товарам."""
from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext

from .. import states
from .. import templates as templ
from ..callback_handlers.product_stats import QUERY_KEY, show_products
from ..helpful import throw_float_message


router = Router()

MAX_QUERY_LENGTH = 100


@router.message(states.ProductStatsStates.waiting_for_query, F.text)
async def handler_product_query(message: types.Message, state: FSMContext):
    query = " ".join(str(message.text or "").split())
    if not query:
        error = "❌ Пустой запрос — отправьте название или слова из него"
    elif len(query) > MAX_QUERY_LENGTH:
        error = f"❌ Слишком длинный запрос — максимум {MAX_QUERY_LENGTH} символов"
    else:
        error = None
    if error:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.product_search_text(error),
            reply_markup=templ.product_search_kb(),
        )
        return
    await state.set_state(None)
    await state.update_data(**{QUERY_KEY: query})
    await show_products(state, message, 0)
