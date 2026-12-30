import asyncio
import html
import os
import uuid

from aiogram import types, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile, InputMediaPhoto

from core.chat_images import MAX_IMAGE_BYTES, MAX_IMAGES, detect_image_type, format_size
from paths import CACHE_DIR
from .. import templates as templ
from .. import states
from ..helpful import throw_float_message

router = Router()
MAX_PHOTO_WIGHT = MAX_IMAGE_BYTES  # максимальный размер картинки в байтах
ALBUM_WAIT_SECONDS = 1.5           # сколько ждём остальные фото альбома
CAPTION_TEXT_LIMIT = 800           # подпись к фото в Telegram — до 1024 символов

# media_group_id → сообщения альбома, пока он собирается
_albums: dict[str, list[types.Message]] = {}


def _image_of(message: types.Message):
    """Картинка из сообщения: (объект файла Telegram, название типа) или (None, None)."""
    if message.photo:
        return message.photo[-1], "Фото"
    if message.animation:
        # Playerok не принимает GIF — отправляем первый кадр (превью)
        thumbnail = message.animation.thumbnail
        if not thumbnail:
            raise TypeError("❌ Неподдерживаемый формат для сообщения")
        return thumbnail, "GIF"
    document = message.document
    if document is not None and (document.mime_type or "").lower().startswith("image/"):
        return document, "Картинка"
    return None, None


def _files_label(files: list[tuple]) -> str:
    kinds: dict[str, int] = {}
    for _file, kind in files:
        kinds[kind] = kinds.get(kind, 0) + 1
    return ", ".join(kind if count == 1 else f"{kind} ×{count}" for kind, count in kinds.items())


@router.message(states.ActionsStates.waiting_for_message_text)
async def handler_waiting_for_password(message: types.Message, state: FSMContext):
    group_id = message.media_group_id
    if group_id:
        # Фото альбома приходят отдельными сообщениями — собираем их и отправляем одним сообщением
        album = _albums.setdefault(group_id, [])
        album.append(message)
        if len(album) > 1:
            return
        await asyncio.sleep(ALBUM_WAIT_SECONDS)
        messages = sorted(_albums.pop(group_id, [message]), key=lambda m: m.message_id)
    else:
        messages = [message]
    await _send_to_playerok_chat(messages, state)


async def _send_to_playerok_chat(messages: list[types.Message], state: FSMContext):
    actual_msg = messages[0]
    temp_paths: list[str] = []
    try:
        await state.set_state(None)
        from plbot.playerokbot import get_playerok_bot

        data = await state.get_data()
        plbot = get_playerok_bot()
        username = data.get("username")
        chat = plbot.get_chat_by_username(username)

        text = next((m.text or m.caption for m in messages if (m.text or m.caption)), None) or ''
        files = []
        for msg in messages:
            file_info, file_type = _image_of(msg)
            if file_info:
                files.append((file_info, file_type))

        if not files and not text:
            raise TypeError("❌ Неподдерживаемый формат для сообщения")
        if len(files) > MAX_IMAGES:
            raise ValueError(f"❌ В одном сообщении можно отправить не больше {MAX_IMAGES} картинок, а в альбоме их {len(files)}")
        for file_info, _file_type in files:
            if file_info.file_size and file_info.file_size > MAX_PHOTO_WIGHT:
                raise ValueError(f"❌ Файл слишком большой, максимальный размер: {format_size(MAX_PHOTO_WIGHT)}")

        sent = None
        if files:
            label = _files_label(files)
            actual_msg = await throw_float_message(
                state=state,
                message=actual_msg,
                text=templ.do_action_text(f"📲 Начинаю отправку: {label}{' + текст' if text else ''}"),
                delete_user_message=False
            ) or actual_msg

            tg_bot = messages[0].bot
            photo_cache_dir = os.path.join(CACHE_DIR, 'photo_cache')
            os.makedirs(photo_cache_dir, exist_ok=True)
            for file_info, _file_type in files:
                downloaded = await tg_bot.download(file_info.file_id)
                file_bytes = downloaded.read()
                ext = detect_image_type(file_bytes) or "jpg"
                temp_photo_path = os.path.join(photo_cache_dir, f"{uuid.uuid4()}.{ext}")
                with open(temp_photo_path, 'wb') as f:
                    f.write(file_bytes)
                temp_paths.append(temp_photo_path)

            # Текст и картинки уходят одним сообщением (сетевые запросы — вне цикла событий Telegram)
            sent = await asyncio.to_thread(plbot.send_message, chat.id, text or None, images=temp_paths)
            if sent:
                quote = text if len(text) <= CAPTION_TEXT_LIMIT else text[:CAPTION_TEXT_LIMIT].rstrip() + "…"
                caption = f"✅ Пользователю <b>{html.escape(str(username))}</b> было отправлено: {label}"
                if text:
                    caption += f"\n<blockquote>{html.escape(quote)}</blockquote>"
                try:
                    await actual_msg.edit_media(
                        media=InputMediaPhoto(
                            media=FSInputFile(temp_paths[0]),
                            caption=templ.do_action_text(caption),
                            parse_mode='HTML'
                        ),
                        reply_markup=templ.destroy_kb(),
                    )
                except Exception:
                    await throw_float_message(
                        state=state,
                        message=actual_msg,
                        text=templ.do_action_text(caption),
                        reply_markup=templ.destroy_kb(),
                        delete_user_message=False
                    )

        elif text:
            sent = await asyncio.to_thread(plbot.send_message, chat.id, text)
            if sent:
                await throw_float_message(
                    state=state,
                    message=actual_msg,
                    text=templ.do_action_text(
                        f"✅ Пользователю <b>{html.escape(str(username))}</b> было отправлено сообщение: <blockquote>{html.escape(text)}</blockquote>"),
                    reply_markup=templ.destroy_kb(),
                    delete_user_message=False
                )

        if not sent:
            raise TypeError(f"❌ Не удалось отправить сообщение, смотри логи")

    except Exception as e:
        error_text = html.escape(str(e))
        await throw_float_message(
            state=state,
            message=actual_msg,
            text=templ.do_action_text(error_text),
            reply_markup=templ.destroy_kb(),
            delete_user_message=False
        )
    finally:
        for path in temp_paths:
            try:
                if os.path.exists(path):
                    os.remove(path)
            except OSError:
                pass


@router.message(states.ActionsStates.waiting_for_manual_delivery)
async def handler_waiting_for_manual_delivery(message: types.Message, state: FSMContext):
    from core.text import esc, safe_error
    from plbot.playerokbot import get_playerok_bot

    raw_text = (message.text or message.caption or "").strip()
    if not raw_text:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.do_action_text("❌ Отправьте текстовое сообщение (строку товара или текст выдачи)."),
            reply_markup=templ.destroy_kb(),
            delete_user_message=False,
        )
        return

    data = await state.get_data()
    rec_id = int(data.get("manual_delivery_rec_id") or 0)
    history_page = int(data.get("manual_delivery_page", -1))
    await state.set_state(None)

    plbot = get_playerok_bot()
    if not plbot or not getattr(plbot, "is_connected", False) or getattr(plbot, "account", None) is None:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.do_action_text("❌ Playerok аккаунт не подключён — не удалось отправить выдачу."),
            reply_markup=templ.destroy_kb(),
            delete_user_message=False,
        )
        return

    try:
        result = await asyncio.to_thread(plbot.manual_deliver_for_record, rec_id, raw_text)
    except Exception as e:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.do_action_text(f"❌ <b>Ошибка ручной выдачи:</b> <code>{esc(safe_error(e))}</code>"),
            reply_markup=templ.destroy_kb(),
            delete_user_message=False,
        )
        return

    if not result.get("ok"):
        err = esc(safe_error(result.get("error") or "Не удалось отправить товар"))
        await throw_float_message(
            state=state,
            message=message,
            text=templ.do_action_text(f"❌ <b>Не удалось выдать товар:</b>\n<blockquote>{err}</blockquote>"),
            reply_markup=templ.destroy_kb(),
            delete_user_message=False,
        )
        return

    rec = result.get("record") or {}
    sent_preview = str(result.get("sent_text") or raw_text)
    if len(sent_preview) > CAPTION_TEXT_LIMIT:
        sent_preview = sent_preview[:CAPTION_TEXT_LIMIT].rstrip() + "…"
    confirm_hint = "\n\n👇 Нажмите ниже, чтобы подтвердить сделку:" if rec.get("deal_id") else ""
    await throw_float_message(
        state=state,
        message=message,
        text=templ.do_action_text(
            f"✅ <b>Товар выдан вручную!</b>\n\n"
            f"👤 <b>Покупатель:</b> {esc(rec.get('buyer') or '—')}\n"
            f"📦 <b>Товар:</b> {esc(rec.get('item_name') or '—')}\n"
            f"💬 <b>Отправлено:</b>\n<blockquote>{esc(sent_preview)}</blockquote>"
            f"{confirm_hint}"
        ),
        reply_markup=templ.delivery_done_kb(
            deal_id=rec.get("deal_id"),
            username=rec.get("buyer"),
            chat_id=rec.get("chat_id"),
            back_history_page=history_page,
        ),
        delete_user_message=False,
    )
