"""Статистика по товарам: список с поиском и сортировкой, карточка товара."""
import math
from datetime import datetime
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from plbot import product_stats as ps

from .. import callback_datas as calls


PRODUCTS_PER_PAGE = 10
BUTTON_NAME_LIMIT = 30


def _money(value) -> str:
    try:
        value = round(float(value), 2)
    except (TypeError, ValueError):
        value = 0.0
    if abs(value - round(value)) < 0.005:
        text = f"{int(round(value)):,}"
    else:
        text = f"{value:,.2f}"
    return text.replace(",", " ").replace(".", ",")


def _int(value) -> str:
    return f"{int(value):,}".replace(",", " ")


def _plural(n: int, one: str, few: str, many: str) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return one
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return few
    return many


def _date(value) -> str:
    if isinstance(value, datetime):
        return value.strftime("%d.%m.%Y")
    try:
        return datetime.fromisoformat(str(value)).strftime("%d.%m.%Y")
    except (TypeError, ValueError):
        return "—"


def _short(name: str, limit: int = BUTTON_NAME_LIMIT) -> str:
    name = " ".join(str(name or "").split())
    return name if len(name) <= limit else name[: limit - 1].rstrip() + "…"


def history_line() -> str:
    """Строка о загрузке последних продаж с Playerok."""
    h = ps.history_state()
    status = h.get("status")
    if status == ps.HISTORY_DONE:
        if not h.get("seen"):
            return "📥 История продаж: на Playerok продаж не нашлось"
        period = ""
        if h.get("oldest_at") and h.get("newest_at"):
            period = f" за {_date(h['oldest_at'])} — {_date(h['newest_at'])}"
        return f"📥 История загружена: {h['seen']} {_plural(h['seen'], 'продажа', 'продажи', 'продаж')}{period}"
    if status == ps.HISTORY_ERROR and not ps.history_import_running():
        error = escape(str(h.get("last_error") or "неизвестная ошибка")[:150])
        return (
            f"⚠️ Загрузка истории остановилась: <code>{error}</code>\n"
            f"Просмотрено {h['seen']} из {ps.HISTORY_LIMIT}. Продолжу при следующем запуске бота "
            f"или по кнопке «🔁 Продолжить загрузку»"
        )
    if ps.history_import_running() or status == ps.HISTORY_RUNNING:
        return (
            f"⏳ Загружаю последние продажи с Playerok: просмотрено {h['seen']} из {ps.HISTORY_LIMIT}. "
            f"Статистика дополнится по ходу загрузки"
        )
    return "⏳ Последние продажи с Playerok загрузятся после подключения к аккаунту"


def product_stats_text(rows: list[dict], page: int, sort: str, query: str = "", notice: str | None = None) -> str:
    total = ps.products_count()
    lines = [
        "📦 <b>Статистика по товарам</b>",
        "",
        f"Товаров в базе: <b>{total}</b> из {ps.MAX_PRODUCTS}",
        f"Сортировка: <b>{ps.SORT_NAMES.get(sort, ps.SORT_NAMES['count'])}</b>",
    ]
    if query:
        lines.append(f"🔎 Поиск: «{escape(query)}» — найдено <b>{len(rows)}</b>")
    lines += ["", history_line(), ""]
    if not rows:
        if query:
            lines.append("Ничего не найдено. Попробуйте часть названия или другие слова.")
        else:
            lines.append("Пока нет проданных товаров.")
    else:
        lines.append("Нажмите на товар, чтобы открыть его статистику.")
    lines += [
        "",
        "<i>Одинаковые названия с разными смайликами или регистром считаются одним товаром.</i>",
    ]
    if notice:
        lines = [notice, ""] + lines
    return "\n".join(lines)


def product_stats_kb(rows: list[dict], page: int, sort: str, query: str = "") -> InlineKeyboardMarkup:
    total_pages = max(1, math.ceil(len(rows) / PRODUCTS_PER_PAGE))
    page = min(max(page, 0), total_pages - 1)
    keyboard = []
    for row in rows[page * PRODUCTS_PER_PAGE:(page + 1) * PRODUCTS_PER_PAGE]:
        keyboard.append([InlineKeyboardButton(
            text=f"{_short(row['name'])} — {_int(row['count'])} шт · {_money(row['sum'])} ₽",
            callback_data=calls.ProductStatsAction(action="open", pid=row["id"], page=page).pack(),
        )])
    if total_pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(
                text="⬅️", callback_data=calls.ProductStatsAction(action="list", page=page - 1).pack()))
        nav.append(InlineKeyboardButton(
            text=f"{page + 1}/{total_pages}", callback_data=calls.ProductStatsAction(action="noop").pack()))
        if page < total_pages - 1:
            nav.append(InlineKeyboardButton(
                text="➡️", callback_data=calls.ProductStatsAction(action="list", page=page + 1).pack()))
        keyboard.append(nav)

    keyboard.append([
        InlineKeyboardButton(text="🔎 Поиск", callback_data=calls.ProductStatsAction(action="search").pack()),
        InlineKeyboardButton(text=f"↕️ {ps.SORT_NAMES.get(sort, ps.SORT_NAMES['count']).capitalize()}",
                             callback_data=calls.ProductStatsAction(action="sort").pack()),
    ])
    if query:
        keyboard.append([InlineKeyboardButton(
            text="✖️ Сбросить поиск", callback_data=calls.ProductStatsAction(action="clear").pack())])
    h = ps.history_state()
    if h.get("status") == ps.HISTORY_ERROR and not ps.history_import_running():
        keyboard.append([InlineKeyboardButton(
            text="🔁 Продолжить загрузку", callback_data=calls.ProductStatsAction(action="history").pack())])
    elif h.get("status") == ps.HISTORY_DONE and not ps.history_import_running():
        keyboard.append([InlineKeyboardButton(
            text="🔄 Пересчитать историю (с комиссией)", callback_data=calls.ProductStatsAction(action="reimport").pack())])
    keyboard.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.StatsNavigation(to="main").pack())])
    return InlineKeyboardMarkup(inline_keyboard=keyboard)


def product_search_text(error: str | None = None) -> str:
    lines = [
        "🔎 <b>Поиск товара</b>",
        "",
        "Отправьте полное название или несколько слов из него — в любом порядке, можно часть слова.",
        "Смайлики и регистр не важны: «gta prem» найдёт «🔥 GTA V Premium».",
    ]
    if error:
        lines = [error, ""] + lines
    return "\n".join(lines)


def product_search_kb() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.ProductStatsAction(action="list").pack())
    ]])


def _ago(days: int | None) -> str:
    if days is None:
        return ""
    if days <= 0:
        return "сегодня"
    if days == 1:
        return "вчера"
    return f"{days} {_plural(days, 'день', 'дня', 'дней')} назад"


def _hour_range(hour: int) -> str:
    return f"{hour:02d}–{(hour + 1) % 24:02d}"


def product_card_text(s: dict) -> str:
    count = s["count"]
    lines = [
        f"📦 <b>{escape(s['name'])}</b>",
        "",
        "<b>Продажи (выручка с учётом комиссии Playerok):</b>",
        f"┣ 📦 Продано: <b>{_int(count)}</b> шт",
        f"┣ 💰 Выручка: <b>{_money(s['sum'])}</b>₽",
        f"┣ 🧾 Средний чек: <b>{_money(s['avg'])}</b>₽",
    ]
    if s["price_min"] is not None and s["price_max"] is not None and s["price_min"] != s["price_max"]:
        lines.append(f"┣ 🏷 Выручка за заказ: от <b>{_money(s['price_min'])}</b> до <b>{_money(s['price_max'])}</b>₽")
    if s["refund_count"]:
        pct = f"{s['refund_pct']:.1f}".replace(".", ",")
        lines.append(f"┗ ↩️ Возвраты: <b>{s['refund_count']}</b> на {_money(s['refund_sum'])}₽ ({pct}%)")
    else:
        lines.append("┗ ↩️ Возвратов не было")

    lines += ["", "<b>Лучшие дни:</b>"]
    best_count, best_sum = s.get("best_count"), s.get("best_sum")
    lines.append(
        f"┣ 🏆 Больше всего продаж: <b>{_int(best_count['count'])}</b> шт — {_date(best_count['date'])}"
        if best_count else "┣ 🏆 Больше всего продаж: —"
    )
    lines.append(
        f"┗ 💰 Больше всего выручки: <b>{_money(best_sum['sum'])}</b>₽ — {_date(best_sum['date'])}"
        if best_sum else "┗ 💰 Больше всего выручки: —"
    )

    lines += ["", "<b>Покупатели:</b>"]
    top = s.get("top_buyer")
    if top:
        purchases = _plural(top["count"], "покупка", "покупки", "покупок")
        lines.append(f"┣ 👤 Самый активный: <b>{escape(top['name'])}</b> — "
                     f"{top['count']} {purchases} на {_money(top['sum'])}₽")
    else:
        lines.append("┣ 👤 Самый активный: —")
    total_buyers = f"{s['buyers_total']}+" if s["buyers_capped"] else str(s["buyers_total"])
    lines.append(f"┗ 👥 Всего: <b>{total_buyers}</b> · купили повторно: <b>{s['repeat_buyers']}</b>")

    lines += ["", "<b>Когда покупают:</b>"]
    if s["times_enough"] and s["top_hours"]:
        hours = ", ".join(_hour_range(h) for h, _ in s["top_hours"])
        days = ", ".join(ps.WEEKDAY_NAMES[d] for d, _ in s["top_weekdays"])
        lines.append(f"┣ 🕐 Часы: {hours}")
        lines.append(f"┗ 📅 Дни: {days}")
    else:
        lines.append(f"┗ Покажу, когда наберётся хотя бы {ps.MIN_SALES_FOR_TIMES} продаж")

    if s["rating_count"]:
        avg = f"{s['rating_avg']:.1f}".replace(".", ",")
        reviews = _plural(s["rating_count"], "отзыв", "отзыва", "отзывов")
        lines += ["", f"⭐ Оценка: <b>{avg}</b> из 5 ({s['rating_count']} {reviews})"]
    else:
        lines += ["", "⭐ Оценка: отзывов с оценкой пока нет"]

    lines += ["", "<b>Расходы и чистыми:</b>"]
    if s.get("premium_sum"):
        lines.append(f"┣ ⭐ Расходы на Премиум: <b>{_money(s['premium_sum'])}</b>₽")
    else:
        lines.append("┣ ⭐ Расходы на Премиум: <b>0</b>₽")
    if s["raise_count"]:
        times = _plural(s["raise_count"], "раз", "раза", "раз")
        lines.append(f"┣ 📈 Поднятия ботом: <b>{_money(s['raise_sum'])}</b>₽ за {s['raise_count']} {times}")
    else:
        lines.append("┣ 📈 Поднятия ботом: не было")
    lines.append(f"┗ 💵 Чистыми (выручка − возвраты − Премиум − поднятия): <b>{_money(s['net'])}</b>₽")

    lines += [
        "",
        "<b>Даты:</b>",
        f"┣ 🆕 Первая продажа: {_date(s['first_at'])}",
        f"┗ 🕓 Последняя: {_date(s['last_at'])}" + (f" ({_ago(s['days_since_last'])})" if s["last_at"] else ""),
        "",
        "<i>Время — московское. Поднятия считаются только оплаченные ботом"
        + (f", по товарам — с {s['raises_since']:%d.%m.%Y}" if s.get("raises_since") else "") + ".</i>",
    ]
    return "\n".join(lines)


def product_card_kb(pid: int, page: int = 0) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="📈 График", callback_data=calls.ChartMenu(
            scope="p", period="30d", action="open", pid=pid, page=page).pack())],
        [InlineKeyboardButton(text="⬅️ К списку", callback_data=calls.ProductStatsAction(action="list", page=page).pack())],
    ])


def product_missing_text() -> str:
    return "❌ Товар не найден — возможно, его вытеснили из базы более свежие товары"


def stats_money(value) -> str:
    """Сумма для подписей: «8 400» или «8 400,50»."""
    return _money(value)
