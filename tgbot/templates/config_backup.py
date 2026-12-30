from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from .. import callback_datas as calls


CONFIG_BACKUP_MENU_CB = "config_backup_menu"
CONFIG_BACKUP_EXPORT_CB = "config_backup_export"
CONFIG_BACKUP_IMPORT_CB = "config_backup_import_start"
CONFIG_BACKUP_CONFIRM_CB = "config_backup_import_confirm"
CONFIG_BACKUP_CANCEL_CB = "config_backup_import_cancel"
CONFIG_BACKUP_TOGGLE_PL_AUTH_CB = "config_backup_toggle_pl_auth"
CONFIG_BACKUP_TOGGLE_PL_PROXY_CB = "config_backup_toggle_pl_proxy"
CONFIG_BACKUP_TOGGLE_TG_SETTINGS_CB = "config_backup_toggle_tg_settings"


def _join_lines(*lines: str) -> str:
    return "\n".join(lines).strip()


def config_backup_warning_block() -> str:
    return _join_lines(
        "🛑 <b>Не передавайте backup-файл третьим лицам.</b>",
        "Тот, кто получит этот файл, может получить доступ к боту,",
        "данным плагинов и аккаунту Playerok.",
    )


def config_backup_text() -> str:
    return _join_lines(
        "💾 <b>Управление backup-конфигом</b>",
        "",
        "📤 <b>Выгрузить backup</b> — скачать текущий файл конфигурации.",
        "📥 <b>Загрузить backup</b> — восстановить данные из своего файла.",
        "",
        config_backup_warning_block(),
        "",
        "👇 Выберите действие:",
    )


def config_backup_kb() -> InlineKeyboardMarkup:
    rows = [
        [InlineKeyboardButton(text="📤 Выгрузить backup", callback_data=CONFIG_BACKUP_EXPORT_CB)],
        [InlineKeyboardButton(text="📥 Загрузить backup", callback_data=CONFIG_BACKUP_IMPORT_CB)],
        [InlineKeyboardButton(text="⬅️ Назад", callback_data=calls.MenuPagination(page=1).pack())],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def config_backup_wait_file_text() -> str:
    return _join_lines(
        "📥 <b>Загрузка backup</b>",
        "",
        "1. Отправьте сюда <b>.zip</b> или <b>.json</b> backup-файл (поддерживается и <b>.json.gz</b>).",
        "2. Я проверю формат, покажу сводку и дам выбрать, переносить ли куки/API-ключ, прокси и настройки Telegram.",
        "3. После подтверждения заменю данные.",
        "",
        config_backup_warning_block(),
    )


def config_backup_wait_file_error_text(error: str) -> str:
    return _join_lines(
        "❌ <b>Файл backup не принят</b>",
        "",
        f"<blockquote>{error}</blockquote>",
        "",
        "📎 Отправьте корректный <b>.zip</b> или <b>.json</b> backup-файл.",
    )


def _format_pl_auth_hint(available: dict) -> str:
    if not available.get("has_playerok_auth"):
        return "нет в backup"
    kind = available.get("playerok_auth_kind")
    if kind == "api_key":
        return "в backup: API-ключ"
    if kind == "cookies":
        return "в backup: cookies"
    return "есть в backup"


def _format_tg_settings_hint(available: dict) -> str:
    if not available.get("has_telegram_settings"):
        return "нет в backup"
    parts: list[str] = []
    users_count = int(available.get("telegram_users_count") or 0)
    if users_count > 0:
        parts.append(f"{users_count} польз.")
    if available.get("has_telegram_proxy"):
        parts.append("прокси задан")
    if not parts:
        return "есть в backup"
    return "в backup: " + ", ".join(parts)


def config_backup_confirm_text(
    summary_html: str,
    options: dict | None = None,
    available: dict | None = None,
) -> str:
    opts = options if isinstance(options, dict) else {}
    avail = available if isinstance(available, dict) else {}

    pl_auth_on = bool(opts.get("transfer_playerok_auth")) and bool(avail.get("has_playerok_auth"))
    pl_proxy_on = bool(opts.get("transfer_playerok_proxy")) and bool(avail.get("has_playerok_proxy"))
    tg_set_on = bool(opts.get("transfer_telegram_settings")) and bool(avail.get("has_telegram_settings"))

    pl_proxy_hint = "в backup: задан" if avail.get("has_playerok_proxy") else "нет в backup"

    def _status(flag: bool) -> str:
        return "✅ перенести из backup" if flag else "❌ оставить текущие"

    return _join_lines(
        "⚠️ <b>Подтверждение восстановления</b>",
        "",
        "Будет выполнена замена данных в:",
        "• <code>bot_settings</code>",
        "• <code>storage/plugins</code> (по папкам плагинов)",
        "",
        "📊 <b>Содержимое загруженного backup:</b>",
        summary_html,
        "",
        "⚙️ <b>Перенос параметров из backup (выберите кнопками ниже):</b>",
        f"• 🔑 Куки / API-ключ Playerok: <b>{_status(pl_auth_on)}</b> <i>({_format_pl_auth_hint(avail)})</i>",
        f"• 🌐 Прокси Playerok: <b>{_status(pl_proxy_on)}</b> <i>({pl_proxy_hint})</i>",
        f"• 🤖 Настройки Telegram (юзеры и прокси): <b>{_status(tg_set_on)}</b> <i>({_format_tg_settings_hint(avail)})</i>",
        "🔒 <i>Токен Telegram-бота никогда не переносится.</i>",
        "",
        "🛟 Перед заменой я отправлю текущий backup как точку отката.",
        "Если отправить его не получится, замена будет отменена.",
        "",
        config_backup_warning_block(),
        "",
        "Подтвердить восстановление?",
    )


def config_backup_confirm_kb(
    options: dict | None = None,
    available: dict | None = None,
) -> InlineKeyboardMarkup:
    opts = options if isinstance(options, dict) else {}
    avail = available if isinstance(available, dict) else {}

    def _btn_text(enabled: bool, present: bool, title: str) -> str:
        if not present:
            return f"➖ {title} (нет в backup)"
        return f"{'✅' if enabled else '❌'} {title}"

    rows = [
        [
            InlineKeyboardButton(
                text=_btn_text(
                    bool(opts.get("transfer_playerok_auth")),
                    bool(avail.get("has_playerok_auth")),
                    "Куки / API-ключ Playerok",
                ),
                callback_data=CONFIG_BACKUP_TOGGLE_PL_AUTH_CB,
            )
        ],
        [
            InlineKeyboardButton(
                text=_btn_text(
                    bool(opts.get("transfer_playerok_proxy")),
                    bool(avail.get("has_playerok_proxy")),
                    "Прокси Playerok",
                ),
                callback_data=CONFIG_BACKUP_TOGGLE_PL_PROXY_CB,
            )
        ],
        [
            InlineKeyboardButton(
                text=_btn_text(
                    bool(opts.get("transfer_telegram_settings")),
                    bool(avail.get("has_telegram_settings")),
                    "Настройки Telegram (юзеры и прокси)",
                ),
                callback_data=CONFIG_BACKUP_TOGGLE_TG_SETTINGS_CB,
            )
        ],
        [
            InlineKeyboardButton(text="✅ Подтвердить", callback_data=CONFIG_BACKUP_CONFIRM_CB),
            InlineKeyboardButton(text="❌ Отменить", callback_data=CONFIG_BACKUP_CANCEL_CB),
        ],
    ]
    return InlineKeyboardMarkup(inline_keyboard=rows)


def config_backup_export_caption(summary_html: str) -> str:
    return _join_lines(
        "✅ <b>Backup успешно выгружен</b>",
        "",
        summary_html,
        "",
        config_backup_warning_block(),
    )


def config_backup_extra_json_caption() -> str:
    return _join_lines(
        "📄 <b>JSON-копия backup</b>",
        "",
        "Исходный <code>.json</code> больше 20 МБ — для загрузки обратно через бота используйте <b>.zip</b> выше.",
    )


def config_backup_before_restore_caption(summary_html: str) -> str:
    return _join_lines(
        "🛟 <b>Текущий backup перед заменой</b>",
        "",
        summary_html,
    )


def config_backup_before_restore_text() -> str:
    return _join_lines(
        "📦 <b>Отправляю текущий backup перед восстановлением...</b>",
        "",
        config_backup_warning_block(),
    )


def config_backup_in_progress_text() -> str:
    return _join_lines(
        "⏳ <b>Применяю backup...</b>",
        "",
        "Пожалуйста, подождите. Идёт замена данных.",
    )


def config_backup_success_text() -> str:
    return _join_lines(
        "✅ <b>Backup успешно применён</b>",
        "",
        "Изменения записаны.",
        "🔄 Выполните <code>/restart</code>, чтобы применить их в работе бота.",
    )
