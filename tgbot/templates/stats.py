import textwrap
from datetime import datetime
from html import escape

from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from plbot.stats import format_period_range, get_stats, period_days, summarize_days

from .. import callback_datas as calls


def _money(value) -> str:
    try:
        return f"{float(value):.2f}"
    except Exception:
        return "0.00"


def _get_balance_info() -> tuple[str, str]:
    total = "н/д"
    available = "н/д"

    try:
        from plbot.playerokbot import get_playerok_bot

        plbot = get_playerok_bot()
        if not plbot or not plbot.is_connected or not plbot.playerok_account:
            return total, available

        acc = plbot.playerok_account.get()
        profile = getattr(acc, "profile", None)
        balance = getattr(profile, "balance", None)
        if not balance:
            return total, available

        total = _money(getattr(balance, "value", 0))
        available = _money(getattr(balance, "available", 0))
    except Exception:
        pass

    return total, available


_PERIOD_TITLES = {
    "today": "За сегодня",
    "calweek": "С понедельника",
    "week": "За 7 дней",
    "month": "За месяц",
    "all": "За всё время",
}


def _fmt_day(key: str) -> str:
    try:
        return datetime.strptime(key, "%Y-%m-%d").strftime("%d.%m.%Y")
    except Exception:
        return key


def top_item_text(top_item: dict | None) -> str:
    """Строка «Самый популярный товар»: только название цитатой —
    без количества и суммы. Используется и в статистике, и в профиле."""
    if not top_item:
        return "🔥 Самый популярный товар: —"
    return (
        "🔥 Самый популярный товар:\n"
        f"<blockquote>{escape(str(top_item['name']))}</blockquote>"
    )


def _journal_lines(summary: dict, period: str, stats) -> str:
    lines = []
    if period == "today":
        # «Лучший день» за один день не имеет смысла
        lines.append(top_item_text(summary.get("top_item")))
        return "\n".join(lines)
    best_day = summary.get("best_day")
    label = "Лучший день месяца" if period == "month" else "Лучший день"
    if best_day:
        best_count = best_day.get("count")
        count_part = f" (<b>{int(best_count)}</b> шт)" if best_count else ""
        lines.append(
            f"🏆 {label}: <b>{_money(best_day['sum'])}</b>₽{count_part}\n"
            f"<blockquote>{_fmt_day(best_day['date'])}</blockquote>"
        )
    else:
        lines.append(f"🏆 {label}: —")
    lines.append(top_item_text(summary.get("top_item")))

    return "\n".join(lines)


def stats_text(period: str = "all"):
    stats = get_stats()
    if period not in _PERIOD_TITLES:
        period = "all"

    if stats is None:
        return textwrap.dedent(
            """
            📊 <b>Статистика Playerok бота</b>

            ❌ Нет данных о статистике
            """
        )

    launch_time = "Не запущен"
    if stats.bot_launch_time:
        try:
            launch_time = stats.bot_launch_time.strftime("%d.%m.%Y %H:%M:%S")
        except (AttributeError, ValueError):
            launch_time = "Ошибка формата даты"

    month_started = "—"
    try:
        if getattr(stats, "month_started_at", None):
            month_started = stats.month_started_at.strftime("%d.%m.%Y %H:%M:%S")
    except Exception:
        pass

    if period in ("today", "week", "calweek"):
        keys = period_days(period)
        summary = summarize_days(keys)
        sales_count = summary["sales_count"]
        refund_count = summary["refund_count"]
        reviews_count = summary["reviews_count"]
        sales_sum = summary["sales_sum"]
        refund_sum = summary["refund_sum"]
        raises_sum = summary["raises_sum"]
        premium_sum = summary["premium_sum"]
    elif period == "month":
        # Счётчики месяца — из агрегатов (они велись и до дневного журнала).
        keys = period_days("month")
        summary = summarize_days(keys)
        sales_count = getattr(stats, "sales_month_count", 0)
        refund_count = getattr(stats, "refund_month_count", 0)
        reviews_count = getattr(stats, "reviews_month_count", 0)
        sales_sum = getattr(stats, "sales_month_sum", 0.0)
        refund_sum = getattr(stats, "refund_month_sum", 0.0)
        raises_sum = getattr(stats, "raises_month_sum", 0.0)
        premium_sum = getattr(stats, "premium_month_sum", 0.0)
    else:
        keys = sorted((getattr(stats, "daily", None) or {}).keys())
        summary = summarize_days(keys)
        sales_count = getattr(stats, "sales_total_count", 0)
        refund_count = getattr(stats, "refund_total_count", 0)
        reviews_count = getattr(stats, "reviews_total_count", 0)
        sales_sum = getattr(stats, "sales_total_sum", 0.0)
        refund_sum = getattr(stats, "refund_total_sum", 0.0)
        raises_sum = getattr(stats, "raises_total_sum", 0.0)
        premium_sum = getattr(stats, "premium_total_sum", 0.0)

    net_sum = round(
        float(sales_sum or 0.0)
        - float(refund_sum or 0.0)
        - float(premium_sum or 0.0)
        - float(raises_sum or 0.0),
        2,
    )
    balance_total, balance_available = _get_balance_info()

    period_span = format_period_range(period)
    if period == "today":
        mode_suffix = f" ({period_span}, с 00:00 МСК)" if period_span else " (с 00:00 МСК)"
    elif period == "calweek":
        days_cnt = len(keys)
        mode_suffix = f" ({period_span}, {days_cnt} дн.)" if period_span else ""
    elif period_span:
        mode_suffix = f" ({period_span})"
    else:
        mode_suffix = ""

    txt = textwrap.dedent(
        f"""
        📊 <b>Статистика Playerok бота</b>

        📅 Дата первого запуска: <b>{launch_time}</b>
        🗓️ Начало текущего месяца: <b>{month_started}</b>

        <b>Режим:</b> {_PERIOD_TITLES[period]}{mode_suffix}

        <b>Баланс:</b>
        ┣ 💰 Всего: <b>{balance_total}</b>₽
        ┗ 💸 Можно вывести: <b>{balance_available}</b>₽

        <b>Продажи:</b>
        ┣ 📦 Всего: <b>{sales_count}</b>
        ┗ 🔄 Возвраты: <b>{refund_count}</b>

        <b>Отзывы:</b>
        ┗ 💬 Получено: <b>{reviews_count}</b>

        <b>Суммы (с учётом комиссии Playerok):</b>
        ┣ 💰 Выручка: <b>{_money(sales_sum)}</b>₽
        ┣ ↩️ Возвраты: <b>{_money(refund_sum)}</b>₽
        ┣ ⭐ Расходы на Премиум: <b>{_money(premium_sum)}</b>₽
        ┣ 📈 Поднятия/восстановления: <b>{_money(raises_sum)}</b>₽
        ┗ 💵 Чистыми: <b>{_money(net_sum)}</b>₽
        """
    ).strip("\n")

    txt += "\n\n" + _journal_lines(summary, period, stats)
    txt += textwrap.dedent(
        """

        ⚠️ Статистика обновляется только во время работы бота. Время — московское.
        """
    )
    return txt


def stats_kb(period: str = "all"):
    def _btn(key: str) -> InlineKeyboardButton:
        mark = "📌" if period == key else "📍"
        return InlineKeyboardButton(
            text=f"{mark} {_PERIOD_TITLES[key]}",
            callback_data=calls.StatsNavigation(to=key).pack(),
        )

    rows = [
        [_btn("today"), _btn("calweek"), _btn("week")],
        [_btn("month"), _btn("all")],
        [
            InlineKeyboardButton(text="📦 По товарам", callback_data=calls.ProductStatsAction(action="list").pack()),
            InlineKeyboardButton(text="📈 График", callback_data=calls.StatsChart(period=period).pack()),
        ],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.MenuPagination(page=1).pack())],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)

