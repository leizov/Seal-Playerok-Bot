"""Меню перед графиком: величины (1–4), период, ник аккаунта."""
from html import escape

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import callback_datas as calls


CHART_METRICS = {
    "count": ("📦", "Продажи", "Продажи, шт", "количество продаж"),
    "sum": ("💰", "Выручка", "Выручка, ₽", "сумма продаж после комиссии Playerok"),
    "raises": ("📈", "Поднятия", "Траты на поднятия, ₽", "сколько бот заплатил за поднятия и восстановления"),
    "net": ("💵", "Чистыми", "Чистыми, ₽", "выручка минус возвраты, Премиум и траты на поднятия"),
}

STATS_CHART_PERIODS = {
    "today": "За сегодня",
    "calweek": "С понедельника",
    "week": "За 7 дней",
    "month": "За месяц",
    "all": "За всё время",
}
PRODUCT_CHART_PERIODS = {
    "7d": "7 дней",
    "30d": "30 дней",
    "all": "Всё время",
}

# Заголовки общих графиков
CHART_TITLES = {
    "today": "Статистика за сегодня",
    "calweek": "Статистика с понедельника",
    "week": "Статистика за 7 дней",
    "month": "Статистика за месяц",
    "all": "Статистика за всё время",
}

SELECTED = "🔵"
UNSELECTED = "⚪"


def chart_periods(scope: str) -> dict:
    return PRODUCT_CHART_PERIODS if scope == "p" else STATS_CHART_PERIODS


def chart_menu_text(scope: str, period: str, prefs: dict, subject: str, account: str | None,
                    raises_note: str | None = None) -> str:
    """subject — «Общая статистика» или название товара."""
    periods = chart_periods(scope)
    lines = [
        f"📈 <b>График — {escape(subject)}</b>",
        "",
        "Выберите 1–4 величины и период, затем нажмите «🖼 Нарисовать».",
        "",
        "<b>Величины:</b>",
    ]
    for key, (icon, _, title, hint) in CHART_METRICS.items():
        if key in prefs["metrics"]:
            lines.append(f"{SELECTED} <b>{icon} {title}</b> — {hint}")
        else:
            lines.append(f"{UNSELECTED} {icon} {title} — {hint}")
    lines += [
        "",
        f"<b>Период:</b> {periods.get(period, '—')}",
    ]
    if prefs["show_account"]:
        lines.append(f"<b>Ник аккаунта:</b> виден ({escape(account)})" if account
                     else "<b>Ник аккаунта:</b> виден (нет подключения к Playerok — на графике не будет)")
    else:
        lines.append("<b>Ник аккаунта:</b> скрыт")
    if len(prefs["metrics"]) >= 2:
        units = {"шт" if m == "count" else "₽" for m in prefs["metrics"]}
        lines.append(
            "<i>Все выбранные величины в рублях — будут на одной шкале.</i>"
            if len(units) == 1
            else "<i>Две панели: сверху «Продажи, шт», снизу рублёвые величины на общей шкале.</i>"
        )
    if raises_note and any(m in ("raises", "net") for m in prefs["metrics"]):
        lines += ["", f"ℹ️ {raises_note}"]
    return "\n".join(lines)


def chart_menu_kb(scope: str, period: str, prefs: dict, pid: int = 0, page: int = 0) -> InlineKeyboardMarkup:
    def cb(action: str, value: str = "-", new_period: str | None = None) -> str:
        return calls.ChartMenu(scope=scope, period=new_period or period, action=action, value=value,
                               pid=pid, page=page).pack()

    metric_buttons = [
        InlineKeyboardButton(
            text=f"{SELECTED if key in prefs['metrics'] else UNSELECTED} {icon} {short}",
            callback_data=cb("metric", key),
        )
        for key, (icon, short, _, _) in CHART_METRICS.items()
    ]
    rows = [metric_buttons[:2], metric_buttons[2:]]

    period_buttons = [
        InlineKeyboardButton(text=f"{SELECTED if key == period else UNSELECTED} {name}",
                             callback_data=cb("period", key, new_period=key))
        for key, name in chart_periods(scope).items()
    ]
    rows += [period_buttons[i:i + 3] for i in range(0, len(period_buttons), 3)]
    rows.append([InlineKeyboardButton(
        text=f"👤 Ник аккаунта: {'виден' if prefs['show_account'] else 'скрыт'}", callback_data=cb("nick"))])
    rows.append([InlineKeyboardButton(text="🖼 Нарисовать", callback_data=cb("draw"))])
    if scope == "p":
        back = calls.ProductStatsAction(action="open", pid=pid, page=page).pack()
    else:
        back = calls.StatsNavigation(to=period).pack()
    rows.append([InlineKeyboardButton(text="⬅️ Назад", callback_data=back)])
    return InlineKeyboardMarkup(inline_keyboard=rows)
