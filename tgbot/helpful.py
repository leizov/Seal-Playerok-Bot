from contextlib import contextmanager
import html
import random
from threading import Lock

from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardMarkup, Message, CallbackQuery
from aiogram.exceptions import TelegramAPIError

from core.text import esc, plain_text, safe_error
from . import templates as templ


_IN_FLIGHT_ACTIONS: set[str] = set()
_IN_FLIGHT_LOCK = Lock()


def try_acquire_action(key: str) -> bool:
    """Атомарно помечает действие как выполняющееся. Возвращает False при повторном клике."""
    clean = str(key or "").strip()
    if not clean:
        return True
    with _IN_FLIGHT_LOCK:
        if clean in _IN_FLIGHT_ACTIONS:
            return False
        _IN_FLIGHT_ACTIONS.add(clean)
        return True


def release_action(key: str) -> None:
    """Снимает блокировку выполняющегося действия."""
    clean = str(key or "").strip()
    if not clean:
        return
    with _IN_FLIGHT_LOCK:
        _IN_FLIGHT_ACTIONS.discard(clean)


@contextmanager
def action_guard(key: str):
    """Контекстный менеджер защиты от двойного клика: yield True если слот захвачен."""
    acquired = try_acquire_action(key)
    try:
        yield acquired
    finally:
        if acquired:
            release_action(key)


def _is_html_parse_error(err: Exception) -> bool:
    msg = (getattr(err, "message", None) or str(err)).lower()
    return (
        "can't parse entities" in msg
        or "unsupported start tag" in msg
        or "unclosed start tag" in msg
        or "can't find end tag" in msg
    )


_RANDOM_USER_AGENTS = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36 Edg/140.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
)


def random_user_agent(exclude: str | None = None) -> str:
    """Случайный User-Agent настоящего браузера. `exclude` — не выдавать это же значение
    (чтобы «Сгенерировать случайный» не предлагал текущий)."""
    choices = [ua for ua in _RANDOM_USER_AGENTS if ua != (exclude or "").strip()] or list(_RANDOM_USER_AGENTS)
    return random.choice(choices)


def user_agent_error(user_agent: str) -> str | None:
    """Проверяет User-Agent перед сохранением. Возвращает текст ошибки или None.

    Настоящий User-Agent состоит только из видимых ASCII-символов
    («Mozilla/5.0 (Windows NT 10.0; ...) Chrome/140...»). Кириллица, эмодзи и
    прочие не-ASCII символы ломают HTTP-заголовок, поэтому такое значение не принимаем.
    """
    value = str(user_agent or "").strip()
    if len(value) < 10:
        return "❌ Слишком короткое значение. Скопируйте User-Agent браузера целиком."
    if len(value) > 512:
        return "❌ Слишком длинное значение (больше 512 символов)."
    bad = sorted({ch for ch in value if not (" " <= ch <= "~")})
    if bad:
        shown = " ".join(repr(ch)[1:-1] for ch in bad[:10])
        return (
            "❌ В User-Agent есть недопустимые символы (кириллица, эмодзи и т.п.): "
            f"<code>{html.escape(shown)}</code>\n"
            "User-Agent должен состоять только из латиницы, цифр и знаков. "
            "Скопируйте его из браузера целиком."
        )
    return None


def get_playerok_bot():
    """Получает экземпляр Playerok бота"""
    from plbot.playerokbot import get_playerok_bot as _get_playerok_bot
    return _get_playerok_bot()


async def do_auth(message: Message, state: FSMContext) -> Message | None:
    """
    Начинает процесс авторизации в боте (запрашивает пароль, указанный в конфиге).

    :param message: Исходное сообщение.
    :type message: `aiogram.types.Message`

    :param state: Исходное состояние.
    :type state: `aiogram.fsm.context.FSMContext`
    """
    from . import states
    
    await state.set_state(states.SystemStates.waiting_for_password)
    return await throw_float_message(
        state=state,
        message=message,
        text=templ.sign_text('🔑 Введите ключ-пароль, указанный вами в конфиге бота ↓'),
        reply_markup=templ.destroy_kb()
    )


async def throw_float_message(state: FSMContext, message: Message, text: str, 
                              reply_markup: InlineKeyboardMarkup = None,
                              callback: CallbackQuery = None,
                              send: bool = False,
                              delete_user_message: bool = True) -> Message | None:
    """
    Изменяет плавающее сообщение (изменяет текст акцентированного сообщения) или родительское сообщение бота, переданное в аргумент `message`.\n
    Если не удалось найти акцентированное сообщение, или это сообщение - команда, отправит новое акцентированное сообщение.

    :param state: Состояние бота.
    :type state: `aiogram.fsm.context.FSMContext`
    
    :param message: Переданный в handler объект сообщения.
    :type message: `aiogram.types.Message`

    :param text: Текст сообщения.
    :type text: `str`

    :param reply_markup: Клавиатура сообщения, _опционально_.
    :type reply_markup: `aiogram.typesInlineKeyboardMarkup.`

    :param callback: CallbackQuery хендлера, для ответа пустой AnswerCallbackQuery, _опционально_.
    :type callback: `aiogram.types.CallbackQuery` or `None`

    :param send: Отправить ли новое акцентированное сообщение, _опционально_.
    :type send: `bool`
    """
    from .telegrambot import get_telegram_bot
    bot = None
    mess = None
    accent_message_id = None
    target_chat_id = None
    try:
        tg_bot = get_telegram_bot()
        if tg_bot is None:
            return None
        bot = tg_bot.bot

        if message is None and callback is not None:
            message = callback.message
        if message is None:
            return None

        data = await state.get_data()
        message_chat = getattr(message, "chat", None)
        target_chat_id = getattr(message_chat, "id", None)
        if target_chat_id is None and callback and callback.from_user:
            target_chat_id = callback.from_user.id

        current_message_id = getattr(message, "message_id", None)
        message_from_user_id = getattr(getattr(message, "from_user", None), "id", None)

        accent_message_id = current_message_id
        if message_from_user_id is not None and message_from_user_id != bot.id:
            accent_message_id = data.get("accent_message_id")
        new_mess_cond = False

        if not send:
            message_text = getattr(message, "text", None)
            if message_text is not None:
                new_mess_cond = (
                    message_from_user_id is not None
                    and message_from_user_id != bot.id
                    and message_text.startswith('/')
                )

            if accent_message_id is not None and not new_mess_cond:
                if (
                    message_from_user_id is not None
                    and message_from_user_id != bot.id
                    and delete_user_message
                    and target_chat_id is not None
                    and current_message_id is not None
                ):
                    try:
                        await bot.delete_message(target_chat_id, current_message_id)
                    except TelegramAPIError:
                        # Сообщение пользователя могло быть уже удалено на предыдущем шаге (например, при пошаговом вводе cookies)
                        pass
                try:
                    mess = await bot.edit_message_text(
                        text=text,
                        reply_markup=reply_markup, 
                        chat_id=target_chat_id, 
                        message_id=accent_message_id, 
                        parse_mode="HTML"
                    )
                except TelegramAPIError as e:
                    err_msg = (getattr(e, "message", None) or str(e)).lower()
                    if _is_html_parse_error(e):
                        try:
                            mess = await bot.edit_message_text(
                                text=plain_text(text)[:4096],
                                reply_markup=reply_markup,
                                chat_id=target_chat_id,
                                message_id=accent_message_id,
                                parse_mode=None,
                            )
                        except TelegramAPIError as e_plain:
                            if "message is not modified" not in str(e_plain).lower():
                                accent_message_id = None
                    elif (
                        "message to edit not found" in err_msg
                        or "message can't be edited" in err_msg
                        or "there is no text in the message to edit" in err_msg
                    ):
                        accent_message_id = None
                    elif "message is not modified" in err_msg:
                        if callback:
                            try:
                                await bot.answer_callback_query(
                                    callback_query_id=callback.id,
                                    show_alert=False,
                                    cache_time=0
                                )
                            except TelegramAPIError:
                                pass
                    elif "query is too old" in err_msg:
                        return
                    else:
                        raise e
        if callback:
            try:
                await bot.answer_callback_query(
                    callback_query_id=callback.id, 
                    show_alert=False, 
                    cache_time=0
                )
            except TelegramAPIError:
                pass
        if (accent_message_id is None or new_mess_cond or send) and target_chat_id is not None:
            try:
                mess = await bot.send_message(
                    chat_id=target_chat_id, 
                    text=text, 
                    reply_markup=reply_markup, 
                    parse_mode="HTML"
                )
            except TelegramAPIError as e:
                if _is_html_parse_error(e):
                    mess = await bot.send_message(
                        chat_id=target_chat_id,
                        text=plain_text(text)[:4096],
                        reply_markup=reply_markup,
                        parse_mode=None,
                    )
                else:
                    raise
    except Exception as e:
        safe_err_html = templ.error_text(esc(safe_error(e)))
        try:
            if bot is not None and accent_message_id is not None and target_chat_id is not None:
                mess = await bot.edit_message_text(
                    chat_id=target_chat_id,
                    reply_markup=templ.destroy_kb(),
                    text=safe_err_html,
                    message_id=accent_message_id,
                    parse_mode="HTML"
                )
            elif bot is not None and target_chat_id is not None:
                mess = await bot.send_message(
                    chat_id=target_chat_id,
                    reply_markup=templ.destroy_kb(),
                    text=safe_err_html,
                    parse_mode="HTML"
                )
        except Exception as e2:
            if "message is not modified" not in str(e2).lower() and bot is not None and target_chat_id is not None:
                mess = await bot.send_message(
                    chat_id=target_chat_id,
                    reply_markup=templ.destroy_kb(),
                    text=templ.error_text(esc(safe_error(e2))),
                    parse_mode="HTML"
                )
    finally:
        if mess: await state.update_data(accent_message_id=mess.message_id)
    return mess

