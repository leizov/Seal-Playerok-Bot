"""
Графики: меню перед рисованием (1–4 величины, период, ник аккаунта) и отправка картинки.
Общая статистика — из дневного журнала, товар — из базы товаров.
"""
import asyncio
from html import escape
from logging import getLogger

from aiogram import Router
from aiogram.fsm.context import FSMContext
from aiogram.types import BufferedInputFile, CallbackQuery

from core import charts
from plbot import product_stats as ps
from plbot.stats import chart_series, format_series_period

from .. import callback_datas as calls
from .. import templates as templ
from ..helpful import get_playerok_bot, throw_float_message


router = Router()
logger = getLogger("seal.telegram.charts")


def _account_name() -> str | None:
    plbot = get_playerok_bot()
    if plbot is None or not getattr(plbot, "is_connected", False):
        return None
    return getattr(getattr(plbot, "account", None), "username", None) or None


def _product_raises_note() -> str | None:
    since = ps.raises_since()
    if since is None:
        return None
    return (f"Траты на поднятия по товарам бот записывает с обновления, установленного "
            f"{since:%d.%m.%Y} — данные есть только с этой даты.")


async def show_chart_menu(callback: CallbackQuery, state: FSMContext, scope: str, period: str,
                          pid: int = 0, page: int = 0):
    periods = templ.chart_periods(scope)
    if period not in periods:
        period = "30d" if scope == "p" else "all"
    if scope == "p":
        summary = ps.product_summary(pid)
        if summary is None:
            await callback.answer(templ.product_missing_text(), show_alert=True)
            return
        subject = summary["name"]
        raises_note = _product_raises_note()
    else:
        subject = "общая статистика"
        raises_note = None
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.chart_menu_text(scope, period, charts.load_prefs(), subject, _account_name(), raises_note),
        reply_markup=templ.chart_menu_kb(scope, period, charts.load_prefs(), pid, page),
        callback=callback,
    )


def _has_gaps(series: dict, keys: list[str]) -> bool:
    return any(v is None for key in keys for v in series["metrics"][key])


def _notes(scope: str, period: str, series: dict, keys: list[str]) -> list[str]:
    """Пояснения к «нет данных» на графике."""
    if not _has_gaps(series, keys):
        return []
    if scope == "p":
        note = _product_raises_note()
        return [note] if note else []
    started = series.get("data_from")
    if started is None:
        return []
    if period == "today":
        return [f"По часам бот записывает с обновления, установленного {started:%d.%m.%Y %H:%M} — "
                f"раньше данных нет."]
    return [f"Дневная статистика ведётся с {started:%d.%m.%Y} — раньше данных нет."]


def _totals(series: dict, keys: list[str]) -> str:
    parts = []
    for key in keys:
        known = [v for v in series["metrics"][key] if v is not None]
        name = templ.CHART_METRICS[key][1]
        if not known:
            parts.append(f"{name}: нет данных")
        elif key == "count":
            parts.append(f"{name}: {int(sum(known))} шт")
        else:
            parts.append(f"{name}: {templ.stats_money(sum(known))} ₽")
    if "count" not in keys:
        known_cnt = [v for v in series["metrics"].get("count") or [] if v is not None]
        if known_cnt:
            parts.insert(0, f"Продажи: {int(sum(known_cnt))} шт")
    return " · ".join(parts)


async def draw_chart(callback: CallbackQuery, scope: str, period: str, pid: int = 0):
    try:
        charts._pil()
    except charts.ChartUnavailable as e:
        await callback.answer(f"❌ {e}", show_alert=True)
        return

    prefs = charts.load_prefs()
    keys = prefs["metrics"]
    top_line = None
    if scope == "p":
        series = ps.product_chart_series(pid, period)
        if series is None:
            await callback.answer(templ.product_missing_text(), show_alert=True)
            return
        title = series["name"]
        no_data_text = "нет данных о поднятиях"
    else:
        series = chart_series(period)
        title = templ.CHART_TITLES[period]
        top = series.get("top_item")
        if top:
            top_line = f"Топ товар: {top['name']} — {top['count']} шт"
        no_data_text = "нет данных"

    await callback.answer("📈 Рисую график…")
    period_text = format_series_period(series)
    metrics = [{"key": key, "values": series["metrics"][key]} for key in keys]
    account = _account_name() if prefs["show_account"] else None
    try:
        png = await asyncio.to_thread(
            charts.render_chart, title, period_text, series["labels"], metrics,
            top_line, account, None, no_data_text,
        )
    except Exception as e:
        logger.error(f"Не удалось нарисовать график «{title}»: {e}")
        await callback.message.answer(f"❌ Не удалось нарисовать график: {escape(str(e))}", parse_mode="HTML")
        return

    caption_lines = [f"📈 <b>{escape(title)}</b>", f"{escape(period_text)} · {escape(_totals(series, keys))}"]
    caption_lines += [f"ℹ️ {escape(note)}" for note in _notes(scope, period, series, keys)]
    await callback.bot.send_photo(
        chat_id=callback.message.chat.id,
        photo=BufferedInputFile(png, filename="chart.png"),
        caption="\n".join(caption_lines),
        parse_mode="HTML",
        reply_markup=templ.destroy_kb(),
    )


@router.callback_query(calls.StatsChart.filter())
async def callback_stats_chart(callback: CallbackQuery, callback_data: calls.StatsChart, state: FSMContext):
    await state.set_state(None)
    await show_chart_menu(callback, state, "s", callback_data.period)


@router.callback_query(calls.ChartMenu.filter())
async def callback_chart_menu(callback: CallbackQuery, callback_data: calls.ChartMenu, state: FSMContext):
    scope = "p" if callback_data.scope == "p" else "s"
    period = callback_data.period
    if period not in templ.chart_periods(scope):
        period = "30d" if scope == "p" else "all"
    action = callback_data.action

    if action == "draw":
        await draw_chart(callback, scope, period, callback_data.pid)
        return

    if action == "metric":
        if callback_data.value not in templ.CHART_METRICS:
            await callback.answer("❌ Неизвестная величина", show_alert=True)
            return
        prefs = charts.load_prefs()
        error = charts.toggle_metric(prefs, callback_data.value)
        if error:
            await callback.answer(error, show_alert=True)
            return
        charts.save_prefs(prefs)
    elif action == "nick":
        prefs = charts.load_prefs()
        prefs["show_account"] = not prefs["show_account"]
        charts.save_prefs(prefs)
    elif action not in ("open", "period"):
        await callback.answer()
        return

    await show_chart_menu(callback, state, scope, period, callback_data.pid, callback_data.page)
