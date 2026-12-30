import asyncio
import functools
import html
import logging
import os

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, FSInputFile

from core.config_backup import (
    BackupExportResult,
    BackupRestoreOptions,
    TELEGRAM_BOT_DOWNLOAD_LIMIT,
    apply_backup_payload,
    export_backup_files,
    format_backup_summary,
    load_backup_payload,
    validate_backup_payload,
)
from settings import Settings as sett

from .. import states
from .. import templates as templ
from ..helpful import throw_float_message


router = Router()
logger = logging.getLogger("seal.telegram.config_backup")

_RESTORE_TOGGLE_MAP = {
    templ.CONFIG_BACKUP_TOGGLE_PL_AUTH_CB: (
        "transfer_playerok_auth",
        "has_playerok_auth",
        "В этом backup нет API-ключа и cookies Playerok.",
    ),
    templ.CONFIG_BACKUP_TOGGLE_PL_PROXY_CB: (
        "transfer_playerok_proxy",
        "has_playerok_proxy",
        "В этом backup прокси Playerok не задан.",
    ),
    templ.CONFIG_BACKUP_TOGGLE_TG_SETTINGS_CB: (
        "transfer_telegram_settings",
        "has_telegram_settings",
        "В этом backup нет настроек Telegram (пользователей и прокси).",
    ),
}


def _backup_summary(payload: dict, backup_path: str, *, is_zip: bool = False) -> str:
    """Сводка для подписи + предупреждение, если файл всё равно больше 20 МБ."""
    summary = format_backup_summary(payload)
    try:
        size_bytes = os.path.getsize(backup_path)
    except OSError:
        size_bytes = 0
    if is_zip:
        summary += "\n🗜 Формат: <b>ZIP-архив</b> (для загрузки обратно в бота используйте именно этот файл)."
    if size_bytes > TELEGRAM_BOT_DOWNLOAD_LIMIT:
        summary += (
            "\n⚠️ Файл больше 20 МБ даже без картинок — загрузить его обратно через бота "
            "не получится (ограничение Telegram)."
        )
    return summary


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


async def _send_exported_backup(
    message,
    exported: BackupExportResult,
    *,
    before_restore: bool = False,
) -> None:
    summary = _backup_summary(
        exported.primary_payload,
        exported.primary_path,
        is_zip=exported.primary_is_zip,
    )
    caption = (
        templ.config_backup_before_restore_caption(summary)
        if before_restore
        else templ.config_backup_export_caption(summary)
    )
    await message.answer_document(
        document=FSInputFile(exported.primary_path, filename=os.path.basename(exported.primary_path)),
        caption=caption,
        parse_mode="HTML",
    )

    if exported.extra_json_path and os.path.exists(exported.extra_json_path):
        try:
            await message.answer_document(
                document=FSInputFile(exported.extra_json_path, filename=os.path.basename(exported.extra_json_path)),
                caption=templ.config_backup_extra_json_caption(),
                parse_mode="HTML",
            )
        except Exception as extra_err:
            logger.warning("Не удалось отправить дополнительный JSON backup: %s", extra_err)


@router.callback_query(F.data == templ.CONFIG_BACKUP_MENU_CB)
async def callback_config_backup_menu(callback: CallbackQuery, state: FSMContext):
    await _remove_pending_backup_from_state(state)
    await state.set_state(None)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.config_backup_text(),
        reply_markup=templ.config_backup_kb(),
        callback=callback,
    )


@router.callback_query(F.data == templ.CONFIG_BACKUP_EXPORT_CB)
async def callback_config_backup_export(callback: CallbackQuery, state: FSMContext):
    config = sett.get("config")
    if callback.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        await callback.answer("❌ Нет доступа к backup", show_alert=True)
        return

    await state.set_state(None)
    exported: BackupExportResult | None = None
    try:
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.do_action_text("📤 Формирую backup-файл..."),
            reply_markup=templ.destroy_kb(),
            callback=callback,
        )

        loop = asyncio.get_running_loop()
        # Если .json > 20 МБ — дополнительно пакуется в .zip и отправляются оба файла (.zip + .json)
        exported = await loop.run_in_executor(None, export_backup_files, "seal_config_backup")

        await callback.message.answer(
            text=templ.config_backup_warning_block(),
            parse_mode="HTML",
        )
        await _send_exported_backup(callback.message, exported, before_restore=False)

        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.config_backup_text(),
            reply_markup=templ.config_backup_kb(),
        )
    except Exception as e:
        logger.exception("Ошибка при выгрузке backup: %s", e)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.error_text(html.escape(str(e))),
            reply_markup=templ.back_kb(templ.CONFIG_BACKUP_MENU_CB),
        )
    finally:
        if exported is not None:
            exported.cleanup()


@router.callback_query(F.data == templ.CONFIG_BACKUP_IMPORT_CB)
async def callback_config_backup_import_start(callback: CallbackQuery, state: FSMContext):
    config = sett.get("config")
    if callback.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        await callback.answer("❌ Нет доступа к backup", show_alert=True)
        return

    await _remove_pending_backup_from_state(state)
    await state.set_state(states.ConfigBackupStates.waiting_for_backup_file)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.config_backup_wait_file_text(),
        reply_markup=templ.back_kb(templ.CONFIG_BACKUP_MENU_CB),
        callback=callback,
    )


@router.callback_query(F.data.in_(tuple(_RESTORE_TOGGLE_MAP.keys())))
async def callback_config_backup_toggle_option(callback: CallbackQuery, state: FSMContext):
    config = sett.get("config")
    if callback.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        await callback.answer("❌ Нет доступа к backup", show_alert=True)
        return

    data = await state.get_data()
    pending_path = data.get("config_backup_pending_path")
    if not pending_path or not os.path.exists(pending_path):
        await state.set_state(None)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.do_action_text(
                "❌ Файл backup для восстановления не найден. Загрузите backup снова."
            ),
            reply_markup=templ.config_backup_kb(),
            callback=callback,
        )
        return

    option_key, available_key, missing_alert = _RESTORE_TOGGLE_MAP[callback.data]
    available = data.get("config_backup_available_sections") or {}
    if not available.get(available_key):
        await callback.answer(missing_alert, show_alert=True)
        return

    options = BackupRestoreOptions.from_dict(data.get("config_backup_restore_options")).to_dict()
    options[option_key] = not bool(options.get(option_key, False))
    await state.update_data(config_backup_restore_options=options)

    summary = data.get("config_backup_pending_summary") or "Файл загружен и ожидает подтверждения."
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.config_backup_confirm_text(summary, options, available),
        reply_markup=templ.config_backup_confirm_kb(options, available),
        callback=callback,
    )


@router.callback_query(F.data == templ.CONFIG_BACKUP_CANCEL_CB)
async def callback_config_backup_import_cancel(callback: CallbackQuery, state: FSMContext):
    await _remove_pending_backup_from_state(state)
    await state.set_state(None)
    await throw_float_message(
        state=state,
        message=callback.message,
        text=templ.do_action_text("❌ Восстановление backup отменено."),
        reply_markup=templ.config_backup_kb(),
        callback=callback,
    )


@router.callback_query(F.data == templ.CONFIG_BACKUP_CONFIRM_CB)
async def callback_config_backup_import_confirm(callback: CallbackQuery, state: FSMContext):
    config = sett.get("config")
    if callback.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        await callback.answer("❌ Нет доступа к backup", show_alert=True)
        return

    data = await state.get_data()
    pending_path = data.get("config_backup_pending_path")
    restore_options = BackupRestoreOptions.from_dict(data.get("config_backup_restore_options"))
    available = data.get("config_backup_available_sections") or {}

    if not pending_path or not os.path.exists(pending_path):
        await state.set_state(None)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.do_action_text(
                "❌ Файл backup для восстановления не найден. Загрузите backup снова."
            ),
            reply_markup=templ.config_backup_kb(),
            callback=callback,
        )
        return

    exported: BackupExportResult | None = None
    try:
        with open(pending_path, "rb") as f:
            payload = load_backup_payload(f.read())
        is_valid, validation_error = validate_backup_payload(payload)
        if not is_valid:
            raise ValueError(validation_error)

        loop = asyncio.get_running_loop()
        exported = await loop.run_in_executor(
            None,
            export_backup_files,
            "pre_restore_backup",
        )

        await callback.message.answer(
            text=templ.config_backup_before_restore_text(),
            parse_mode="HTML",
        )

        try:
            await _send_exported_backup(callback.message, exported, before_restore=True)
        except Exception as send_error:
            raise RuntimeError(
                f"Не удалось отправить текущий backup. Замена отменена: {send_error}"
            ) from send_error

        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.config_backup_in_progress_text(),
            reply_markup=templ.destroy_kb(),
            callback=callback,
        )

        await loop.run_in_executor(
            None,
            functools.partial(
                apply_backup_payload,
                payload,
                restore_options,
                actor_user_id=callback.from_user.id,
            ),
        )
        await _remove_pending_backup_from_state(state)
        await state.set_state(None)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.config_backup_success_text(),
            reply_markup=templ.config_backup_kb(),
        )
    except Exception as e:
        logger.exception("Ошибка при применении backup: %s", e)
        await throw_float_message(
            state=state,
            message=callback.message,
            text=templ.do_action_text(
                f"❌ Не удалось применить backup: <code>{html.escape(str(e))}</code>"
            ),
            reply_markup=templ.config_backup_confirm_kb(restore_options.to_dict(), available),
        )
    finally:
        if exported is not None:
            exported.cleanup()
