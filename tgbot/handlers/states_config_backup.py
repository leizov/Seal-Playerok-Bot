import asyncio
import html
import os

from aiogram import F, Router, types
from aiogram.fsm.context import FSMContext

from core.config_backup import (
    BackupRestoreOptions,
    TELEGRAM_BOT_DOWNLOAD_LIMIT,
    format_backup_summary,
    inspect_backup_transferable_sections,
    load_backup_payload,
    save_backup_payload_to_zip,
    validate_backup_payload,
)

from .. import states
from .. import templates as templ
from ..helpful import throw_float_message


router = Router()

_ALLOWED_BACKUP_EXTENSIONS = (".zip", ".json", ".json.gz", ".gz")


async def _remove_pending_backup_from_state(state: FSMContext) -> None:
    data = await state.get_data()
    pending_path = data.get("config_backup_pending_path")
    if pending_path and os.path.exists(pending_path):
        try:
            os.remove(pending_path)
        except OSError:
            pass
    await state.update_data(
        config_backup_pending_path=None,
        config_backup_pending_summary=None,
        config_backup_restore_options=None,
        config_backup_available_sections=None,
    )


@router.message(states.ConfigBackupStates.waiting_for_backup_file, F.document)
async def handler_waiting_for_config_backup_file(message: types.Message, state: FSMContext):
    try:
        file_name = message.document.file_name or ""
        if not file_name.lower().endswith(_ALLOWED_BACKUP_EXTENSIONS):
            raise ValueError("Файл должен быть в формате .zip, .json или .json.gz")
        if (message.document.file_size or 0) > TELEGRAM_BOT_DOWNLOAD_LIMIT:
            raise ValueError(
                "Файл больше 20 МБ — Telegram не даёт боту скачать такой файл. "
                "Сожмите .json в .zip (или используйте команду python -m core.config_backup <файл.json>) "
                "и отправьте получившийся .zip."
            )

        file_info = await message.bot.get_file(message.document.file_id)
        downloaded_file = await message.bot.download_file(file_info.file_path)
        file_bytes = downloaded_file if isinstance(downloaded_file, bytes) else downloaded_file.read()

        payload = load_backup_payload(file_bytes)
        is_valid, validation_error = validate_backup_payload(payload)
        if not is_valid:
            raise ValueError(validation_error)

        loop = asyncio.get_running_loop()
        pending_path = await loop.run_in_executor(
            None,
            save_backup_payload_to_zip,
            payload,
            "pending_restore_backup",
        )
        summary = format_backup_summary(payload)
        available = inspect_backup_transferable_sections(payload)
        # По умолчанию все 3 чувствительных блока НЕ переносятся (сохраняются текущие).
        options = BackupRestoreOptions().to_dict()

        await _remove_pending_backup_from_state(state)
        await state.update_data(
            config_backup_pending_path=pending_path,
            config_backup_pending_summary=summary,
            config_backup_restore_options=options,
            config_backup_available_sections=available,
        )
        await state.set_state(states.ConfigBackupStates.waiting_for_restore_confirmation)

        await throw_float_message(
            state=state,
            message=message,
            text=templ.config_backup_confirm_text(summary, options, available),
            reply_markup=templ.config_backup_confirm_kb(options, available),
        )
    except Exception as e:
        await throw_float_message(
            state=state,
            message=message,
            text=templ.config_backup_wait_file_error_text(html.escape(str(e))),
            reply_markup=templ.back_kb(templ.CONFIG_BACKUP_MENU_CB),
        )


@router.message(states.ConfigBackupStates.waiting_for_backup_file)
async def handler_waiting_for_config_backup_file_invalid_input(message: types.Message, state: FSMContext):
    await throw_float_message(
        state=state,
        message=message,
        text=templ.config_backup_wait_file_text(),
        reply_markup=templ.back_kb(templ.CONFIG_BACKUP_MENU_CB),
    )


@router.message(states.ConfigBackupStates.waiting_for_restore_confirmation)
async def handler_waiting_for_config_backup_confirmation(message: types.Message, state: FSMContext):
    data = await state.get_data()
    summary = data.get("config_backup_pending_summary")
    if not summary:
        summary = "Файл уже загружен и ожидает подтверждения."
    options = data.get("config_backup_restore_options") or BackupRestoreOptions().to_dict()
    available = data.get("config_backup_available_sections") or {}

    await throw_float_message(
        state=state,
        message=message,
        text=templ.config_backup_confirm_text(summary, options, available),
        reply_markup=templ.config_backup_confirm_kb(options, available),
    )
