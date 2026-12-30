import textwrap
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton

from .. import callback_datas as calls


def error_text(placeholder: str):
    txt = textwrap.dedent(f"""
        <b>❌ Возникла ошибка </b>

        <blockquote>{placeholder}</blockquote>
    """)
    return txt


def back_kb(cb: str):
    rows = [[InlineKeyboardButton(text="⬅️ Назад", callback_data=cb)]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def confirm_kb(confirm_cb: str, cancel_cb: str):
    rows = [[
        InlineKeyboardButton(text="✅ Подтвердить", callback_data=confirm_cb),
        InlineKeyboardButton(text="❌ Отменить", callback_data=cancel_cb)
    ]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def destroy_kb():

    rows = [[InlineKeyboardButton(text="❌ Закрыть", callback_data="destroy")]]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def do_action_text(placeholder: str):
    return textwrap.dedent(str(placeholder)).strip()


def log_text(title: str, text: str, by: str = None):
    # Убираем dedent для корректного отображения отступов в Telegram
    txt = f"<b>{title}</b>\n\n{text}"
    if by:
        txt += f"\n\n<i>{by}</i>"
    return txt


def log_new_mess_kb(username: str, chat_id: str = None):
    rows = [
        [
            InlineKeyboardButton(text="💬 Написать", callback_data=calls.RememberUsername(name=username, do="send_mess").pack()),
            InlineKeyboardButton(text="📋 Заготовки", callback_data=calls.RememberUsername(name=username, do="quick_reply").pack()),
        ]
    ]
    if chat_id:
        rows.append([InlineKeyboardButton(text="📜 Просмотр чата", callback_data=calls.ChatHistory(chat_id=chat_id).pack())])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def log_new_deal_kb(username: str, deal_id: str, chat_id: str = None):
    rows = [
        [
            InlineKeyboardButton(text="💬 Написать", callback_data=calls.RememberUsername(name=username, do="send_mess").pack()),
            InlineKeyboardButton(text="📋 Заготовки", callback_data=calls.RememberUsername(name=username, do="quick_reply").pack()),
        ],
    ]
    if chat_id:
        rows.append([
            InlineKeyboardButton(text="🧾 Просмотр сделки", callback_data=calls.DealView(de_id=deal_id).pack()),
            InlineKeyboardButton(text="📜 Просмотр чата", callback_data=calls.ChatHistory(chat_id=chat_id).pack()),
        ])
    else:
        rows.append([InlineKeyboardButton(text="🧾 Просмотр сделки", callback_data=calls.DealView(de_id=deal_id).pack())])
    rows.append([InlineKeyboardButton(text="🔗 Ссылка", url=f"https://playerok.com/deal/{deal_id}/")])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def log_delivery_failed_kb(
    record_id: int | None,
    deal_id: str | None,
    username: str | None = None,
    chat_id: str | None = None,
    can_retry: bool = True,
) -> InlineKeyboardMarkup:
    """Кнопки довыдачи в 1 клик под алертом о сбое авто-выдачи или пустом складе."""
    rows: list[list[InlineKeyboardButton]] = []
    if record_id:
        action_row: list[InlineKeyboardButton] = []
        if can_retry:
            action_row.append(
                InlineKeyboardButton(
                    text="🔁 Повторить выдачу",
                    callback_data=calls.DeliveryRetryAction(rec_id=int(record_id), action="retry").pack(),
                )
            )
        action_row.append(
            InlineKeyboardButton(
                text="📦 Выдать вручную",
                callback_data=calls.DeliveryRetryAction(rec_id=int(record_id), action="manual").pack(),
            )
        )
        rows.append(action_row)

    deal_row: list[InlineKeyboardButton] = []
    if deal_id:
        deal_row.append(
            InlineKeyboardButton(
                text="✅ Подтвердить сделку",
                callback_data=calls.RememberDealId(de_id=str(deal_id), do="complete").pack(),
            )
        )
    if username:
        deal_row.append(
            InlineKeyboardButton(
                text="💬 Написать",
                callback_data=calls.RememberUsername(name=str(username), do="send_mess").pack(),
            )
        )
    if deal_row:
        rows.append(deal_row)

    nav_row: list[InlineKeyboardButton] = []
    if chat_id:
        nav_row.append(
            InlineKeyboardButton(
                text="📜 Чат",
                callback_data=calls.ChatHistory(chat_id=str(chat_id)).pack(),
            )
        )
    if deal_id:
        nav_row.append(InlineKeyboardButton(text="🔗 Сделка", url=f"https://playerok.com/deal/{deal_id}/"))
    if nav_row:
        rows.append(nav_row)

    return InlineKeyboardMarkup(inline_keyboard=rows)


def delivery_done_kb(
    deal_id: str | None,
    username: str | None = None,
    chat_id: str | None = None,
    back_history_page: int = -1,
) -> InlineKeyboardMarkup:
    """Клавиатура после успешной 1-клик довыдачи — предлагает сразу подтвердить сделку."""
    rows: list[list[InlineKeyboardButton]] = []
    if deal_id:
        rows.append([
            InlineKeyboardButton(
                text="✅ Подтвердить сделку",
                callback_data=calls.RememberDealId(de_id=str(deal_id), do="complete").pack(),
            )
        ])
    extra_row: list[InlineKeyboardButton] = []
    if deal_id:
        extra_row.append(
            InlineKeyboardButton(
                text="🧾 Сделка",
                callback_data=calls.DealView(de_id=str(deal_id)).pack(),
            )
        )
    if chat_id:
        extra_row.append(
            InlineKeyboardButton(
                text="📜 Чат",
                callback_data=calls.ChatHistory(chat_id=str(chat_id)).pack(),
            )
        )
    if extra_row:
        rows.append(extra_row)
    if back_history_page >= 0:
        rows.append([
            InlineKeyboardButton(
                text="⬅️ К истории выдач",
                callback_data=calls.DeliveryHistoryPagination(page=back_history_page).pack(),
            )
        ])
    else:
        rows.append([InlineKeyboardButton(text="❌ Закрыть", callback_data="destroy")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def deal_view_kb(
    username: str | None,
    deal_id: str,
    deal_status,
    chat_id: str | None = None,
    back_cb: str | None = None,
) -> InlineKeyboardMarkup:
    status_name = getattr(deal_status, "name", str(deal_status) if deal_status is not None else "")
    allow_complete = status_name in ("PAID", "PENDING")
    allow_refund = status_name != "ROLLED_BACK"

    first_row = []
    if allow_refund:
        first_row.append(
            InlineKeyboardButton(
                text="↩️ Оформить возврат",
                callback_data=calls.RememberDealId(de_id=deal_id, do="refund").pack(),
            )
        )
    if allow_complete:
        first_row.append(
            InlineKeyboardButton(
                text="✅ Подтвердить товар",
                callback_data=calls.RememberDealId(de_id=deal_id, do="complete").pack(),
            )
        )

    rows = []
    if first_row:
        rows.append(first_row)
    if username:
        rows.append(
            [
                InlineKeyboardButton(
                    text="💬 Написать",
                    callback_data=calls.RememberUsername(name=username, do="send_mess").pack(),
                )
            ]
        )
    if chat_id:
        rows.append(
            [
                InlineKeyboardButton(
                    text="📜 Просмотр чата",
                    callback_data=calls.ChatHistory(chat_id=chat_id).pack(),
                )
            ]
        )
    deal_link_button = InlineKeyboardButton(text="🔗 Открыть сделку", url=f"https://playerok.com/deal/{deal_id}/")
    if back_cb:
        rows.append(
            [
                InlineKeyboardButton(text="⬅️ Назад", callback_data=back_cb),
                deal_link_button,
            ]
        )
    else:
        rows.append([deal_link_button])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def log_new_review_kb(username: str, deal_id: str, chat_id: str = None):
    rows = [
        # [InlineKeyboardButton(text="💬🌟 Ответить на отзыв", callback_data=calls.RememberDealId(de_id=deal_id, do="answer_rev").pack())],
        [
            InlineKeyboardButton(text="💬 Написать", callback_data=calls.RememberUsername(name=username, do="send_mess").pack()),
            InlineKeyboardButton(text="📋 Заготовки", callback_data=calls.RememberUsername(name=username, do="quick_reply").pack()),
        ]
    ]
    if chat_id:
        rows.append([InlineKeyboardButton(text="📜 Просмотр чата", callback_data=calls.ChatHistory(chat_id=chat_id).pack())])
    kb = InlineKeyboardMarkup(inline_keyboard=rows)
    return kb


def sign_text(placeholder: str):
    txt = textwrap.dedent(f"""
        🔐 <b>Авторизация</b>
        \n{placeholder}
    """)
    return txt


def call_seller_text(calling_name, chat_link):
    txt = textwrap.dedent(f"""
        🆘 <b>{calling_name}</b> требуется ваша помощь!
        {chat_link}
    """)
    return txt
