from aiogram.filters.callback_data import CallbackData


class RememberUsername(CallbackData, prefix="rech"):
    name: str
    do: str


class RememberDealId(CallbackData, prefix="rede"):
    de_id: str
    do: str


class ConfirmDealAction(CallbackData, prefix="cfmd"):
    de_id: str
    do: str


class DeliveryRetryAction(CallbackData, prefix="dlvrt"):
    rec_id: int
    action: str  # "retry" | "manual"
    page: int = -1


class DealView(CallbackData, prefix="dealv"):
    de_id: str


class DealViewFromDeals(CallbackData, prefix="dealvd"):
    de_id: str


class DealItemView(CallbackData, prefix="dealit"):
    de_id: str


class DealsAction(CallbackData, prefix="dact"):
    action: str
    value: str | None = None


class ItemViewFromItems(CallbackData, prefix="itmv"):
    it_id: str


class ItemsAction(CallbackData, prefix="iact"):
    action: str
    value: str | None = None


class ChatsAction(CallbackData, prefix="cact"):
    action: str
    value: str | None = None


class ReviewsAction(CallbackData, prefix="rvact"):
    action: str  # refresh (перезагрузить), open (из кэша), noop


class ReviewsPage(CallbackData, prefix="rvpg"):
    page: int


class ReviewsFilter(CallbackData, prefix="rvflt"):
    rating: int  # 0 — все оценки, 1..5 — только с такой оценкой
    text: int    # 1 — только отзывы с текстом


class ReviewView(CallbackData, prefix="rvv"):
    rv_id: str


class ReviewDeal(CallbackData, prefix="rvdl"):
    rv_id: str


class ReviewChat(CallbackData, prefix="rvch"):
    rv_id: str


class WithdrawAction(CallbackData, prefix="wdr"):
    action: str
    value: str | None = None


class DeleteIncludedRestoreItem(CallbackData, prefix="delinre"):
    index: int


class DeleteExcludedRestoreItem(CallbackData, prefix="delexre"):
    index: int


class AutoResponseToggle(CallbackData, prefix="artog"):
    message_type: str  # greeting, confirmation_seller, confirmation_buyer, deal_has_problem, deal_problem_resolved, review


class AutoResponseEdit(CallbackData, prefix="aredit"):
    message_type: str  # greeting, confirmation_seller, confirmation_buyer, deal_has_problem, deal_problem_resolved, review


class LogsAction(CallbackData, prefix="logact"):
    action: str


class ChatHistory(CallbackData, prefix="chath"):
    chat_id: str


class QuickReplySelect(CallbackData, prefix="qrsel"):
    username: str
    reply_name: str


class QuickReplyAction(CallbackData, prefix="qract"):
    action: str  # add, edit, delete, confirm_edit, confirm_delete, cancel_send
    reply_name: str | None = None


class ReviewMonitorToggle(CallbackData, prefix="rmtog"):
    pass  # Просто переключение вкл/выкл


class ReviewMonitorAction(CallbackData, prefix="rmact"):
    action: str  # set_days


class SetWatermark(CallbackData, prefix="setwm"):
    value: str


class GreetingCooldownEdit(CallbackData, prefix="grcool"):
    pass  # Активирует режим ввода нового интервала


class DeleteIncludedRaiseItem(CallbackData, prefix="delinra"):
    index: int


class DeleteExcludedRaiseItem(CallbackData, prefix="delexra"):
    index: int


class ErrorStatsDay(CallbackData, prefix="errday"):
    day: str


class DeleteIncludedAutoCompleteItem(CallbackData, prefix="delinac"):
    index: int


class DeleteExcludedAutoCompleteItem(CallbackData, prefix="delexac"):
    index: int


# ── Выгрузка / загрузка авто-выдач ──

class AutoDeliveryTransferNav(CallbackData, prefix="adtnav"):
    view: str  # "sel" — экран выбранных, "pick" — список для добавления
    page: int


class AutoDeliveryTransferPick(CallbackData, prefix="adtpk"):
    index: int
    view: str
    page: int


class AutoDeliveryTransferFormat(CallbackData, prefix="adtfmt"):
    scope: str  # "main" — из меню выгрузки, "one" — из карточки авто-выдачи
    fmt: str    # "txt" | "json" | "text"


class AutoDeliveryTransferConflict(CallbackData, prefix="adtcf"):
    action: str  # "replace" | "skip" | "replace_all" | "skip_all"


# ── Картинки в сообщениях (автоответы, авто-выдача) ──

class ChatImagesAction(CallbackData, prefix="cimg"):
    owner: str   # "ar" — автоответ, "ad" — авто-выдача
    key: str     # тип автоответа (greeting, review, …) или индекс авто-выдачи
    action: str  # menu | add | show | del | preview | clear | clear_yes
    index: int = -1


class AutoResponseClearText(CallbackData, prefix="arclr"):
    message_type: str
    confirm: int = 0


# ── Паки автоподнятия ──

class RaisePacksPagination(CallbackData, prefix="rpkpag"):
    page: int


class RaisePackAction(CallbackData, prefix="rpk"):
    pid: str      # id пака
    action: str   # open | toggle | mode | mode_pick | mode_save | interval | timings | rename | up | down | delete | delete_yes
                  # phrases | phrase_add | phrase_file | phrase_del | lots | raise | raise_yes
                  # schedule | seg | seg_add | seg_time | seg_pos | seg_cd | seg_del | seg_skip | seg_cd_set | seg_cd_again
    index: int = 0  # страница фраз (phrases), номер фразы (phrase_del), режим (mode_pick, mode_save),
                    # id участка (seg*), минуты кулдауна (seg_cd_set)
