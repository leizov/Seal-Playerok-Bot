from aiogram.filters.callback_data import CallbackData


class MenuNavigation(CallbackData, prefix="menpag"):
    to: str


class SettingsNavigation(CallbackData, prefix="sepag"):
    to: str


class BotSettingsNavigation(CallbackData, prefix="bspag"):
    to: str


class ItemsSettingsNavigation(CallbackData, prefix="ispag"):
    to: str


class InstructionNavigation(CallbackData, prefix="inspag"):
    to: str


class ProfileNavigation(CallbackData, prefix="propag"):
    to: str


class MessagesNavigation(CallbackData, prefix="mespag"):
    to: str


class StatsNavigation(CallbackData, prefix="stapag"):
    to: str


class StatsChart(CallbackData, prefix="stchart"):
    # today | calweek | week | month | all — открывает меню графика общей статистики
    period: str


class ChartMenu(CallbackData, prefix="chm"):
    # scope: s — общая статистика, p — товар (pid, page — страница списка товаров)
    # action: open | metric | period | nick | draw | noop; value — величина или период
    scope: str
    period: str
    action: str
    # пустую строку aiogram превращает в None, и кнопка не срабатывает — поэтому «-»
    value: str = "-"
    pid: int = 0
    page: int = 0


class ProductStatsAction(CallbackData, prefix="prst"):
    # list | open | sort | search | clear | history | noop
    action: str
    pid: int = 0
    page: int = 0


class LogsNavigation(CallbackData, prefix="lopag"):
    to: str


class ReviewMonitorNavigation(CallbackData, prefix="rmpag"):
    to: str


class ErrorStatsNavigation(CallbackData, prefix="errpag"):
    to: str
