from __future__ import annotations

import base64
import copy
from dataclasses import dataclass
import gzip
import io
import json
import os
from pathlib import PurePosixPath
import re
import stat
import sys
import tempfile
import zipfile
from datetime import datetime, timezone
from typing import Any

import paths


BACKUP_SCHEMA = "seal_config_backup"
BACKUP_VERSION = 1
BACKUP_ZIP_VERSION = 2
BACKUP_ZIP_MANIFEST = "manifest.json"

_BOT_SETTINGS_EXCLUDED_EXTENSIONS = {".py", ".pyc", ".pyo"}
_PLUGIN_EXCLUDED_EXTENSIONS = {".log"}
_CONFIG_REL_PATH = "config.json"
# Картинки для чатов (автоответы, авто-выдача) — bot_settings/chat_images/
_CHAT_IMAGES_PREFIX = "chat_images/"
# Telegram не даёт боту скачать файл больше 20 МБ: такой backup не загрузить обратно через бота
TELEGRAM_BOT_DOWNLOAD_LIMIT = 20 * 1000 * 1000
# Максимальный размер файла, который Telegram разрешает боту отправить пользователю (50 МБ)
TELEGRAM_BOT_UPLOAD_LIMIT = 50 * 1000 * 1000
# Защита от zip/gzip-бомб при загрузке архива backup
MAX_BACKUP_UNCOMPRESSED_BYTES = 150 * 1024 * 1024
MAX_BACKUP_ARCHIVE_FILES = 5000
_MACHINE_SPECIFIC_CONFIG_SECTIONS = ("telegram",)


@dataclass
class BackupRestoreOptions:
    """Выбор пользователя при загрузке backup: какие чувствительные параметры переносить."""
    transfer_playerok_auth: bool = False
    transfer_playerok_proxy: bool = False
    transfer_telegram_settings: bool = False

    def to_dict(self) -> dict[str, bool]:
        return {
            "transfer_playerok_auth": bool(self.transfer_playerok_auth),
            "transfer_playerok_proxy": bool(self.transfer_playerok_proxy),
            "transfer_telegram_settings": bool(self.transfer_telegram_settings),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "BackupRestoreOptions":
        if not isinstance(data, dict):
            return cls()
        return cls(
            transfer_playerok_auth=bool(data.get("transfer_playerok_auth", False)),
            transfer_playerok_proxy=bool(data.get("transfer_playerok_proxy", False)),
            transfer_telegram_settings=bool(data.get("transfer_telegram_settings", False)),
        )


@dataclass
class BackupExportResult:
    """Результат выгрузки backup: основной файл для восстановления + (опционально) доп. JSON."""
    primary_path: str
    primary_payload: dict[str, Any]
    primary_is_zip: bool = False
    extra_json_path: str | None = None
    extra_json_payload: dict[str, Any] | None = None

    def cleanup(self) -> None:
        for file_path in (self.primary_path, self.extra_json_path):
            if file_path and os.path.exists(file_path):
                try:
                    os.remove(file_path)
                except OSError:
                    pass


def _normalize_rel_path(path: str) -> str:
    return path.replace("\\", "/").strip("/")


def _is_safe_relative_path(path: str) -> bool:
    if not isinstance(path, str) or not path.strip():
        return False
    if path.startswith(("/", "\\")):
        return False
    if re.match(r"^[A-Za-z]:", path):
        return False

    normalized = _normalize_rel_path(path)
    if not normalized:
        return False

    parts = normalized.split("/")
    for part in parts:
        if not part or part in {".", ".."}:
            return False
        if ":" in part or "\x00" in part:
            return False
    return True


def _resolve_path_inside_root(root: str, rel_path: str) -> str:
    normalized = _normalize_rel_path(rel_path)
    if not _is_safe_relative_path(normalized):
        raise ValueError(f"Unsafe relative path: {rel_path!r}")

    root_abs = os.path.abspath(root)
    target_abs = os.path.abspath(os.path.join(root_abs, *normalized.split("/")))
    if os.path.commonpath([root_abs, target_abs]) != root_abs:
        raise ValueError(f"Path escapes backup scope: {rel_path!r}")
    return target_abs


def _iter_scope_files(root: str, excluded_extensions: set[str]) -> list[tuple[str, str]]:
    if not os.path.isdir(root):
        return []

    result: list[tuple[str, str]] = []
    for current_root, _, files in os.walk(root):
        for filename in files:
            ext = os.path.splitext(filename)[1].lower()
            if ext in excluded_extensions:
                continue
            abs_path = os.path.join(current_root, filename)
            rel_path = os.path.relpath(abs_path, root).replace("\\", "/")
            result.append((rel_path, abs_path))
    result.sort(key=lambda item: item[0])
    return result


def _serialize_bytes(payload: bytes) -> dict[str, str]:
    try:
        return {"encoding": "utf-8", "content": payload.decode("utf-8")}
    except UnicodeDecodeError:
        return {"encoding": "base64", "content": base64.b64encode(payload).decode("ascii")}


def _serialize_file(abs_path: str) -> dict[str, str]:
    with open(abs_path, "rb") as f:
        payload = f.read()
    return _serialize_bytes(payload)


def _decode_entry(entry: dict[str, Any]) -> bytes:
    encoding = entry.get("encoding")
    content = entry.get("content")
    if encoding not in {"utf-8", "base64"}:
        raise ValueError(f"Unsupported entry encoding: {encoding!r}")
    if not isinstance(content, str):
        raise ValueError("Entry content must be a string")

    if encoding == "utf-8":
        return content.encode("utf-8")

    try:
        return base64.b64decode(content.encode("ascii"), validate=True)
    except Exception as e:
        raise ValueError(f"Invalid base64 file payload: {e}") from e


def _validate_entry(entry: Any, context: str) -> None:
    if not isinstance(entry, dict):
        raise ValueError(f"{context}: file entry must be an object")
    encoding = entry.get("encoding")
    content = entry.get("content")
    if encoding not in {"utf-8", "base64"}:
        raise ValueError(f"{context}: unsupported encoding {encoding!r}")
    if not isinstance(content, str):
        raise ValueError(f"{context}: content must be a string")


def _write_file_atomic(abs_path: str, raw_data: bytes) -> None:
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".cfg_backup_", dir=os.path.dirname(abs_path))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw_data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, abs_path)
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _cleanup_empty_dirs(root: str) -> None:
    if not os.path.isdir(root):
        return
    for current_root, dirs, files in os.walk(root, topdown=False):
        if current_root == root:
            continue
        if dirs or files:
            continue
        try:
            os.rmdir(current_root)
        except OSError:
            pass


def _safe_remove_file(abs_path: str) -> None:
    if os.path.isfile(abs_path):
        os.remove(abs_path)


_PLAYEROK_AUTH_FIELDS = (
    "api_key",
    "token",
    "cookies",
    "user_id",
    "username",
    "user_agent",
)
_PLAYEROK_PROXY_FIELDS = ("proxy",)
_TELEGRAM_CONNECTION_FIELDS = (
    "mode",
    "proxy",
    "custom_api_url",
    "auto_fallback",
)


def _normalize_signed_users(raw: Any) -> list[int]:
    if not isinstance(raw, list):
        return []
    result: list[int] = []
    seen: set[int] = set()
    for item in raw:
        try:
            uid = int(item)
        except (TypeError, ValueError):
            continue
        if uid in seen:
            continue
        seen.add(uid)
        result.append(uid)
    return result


def inspect_backup_transferable_sections(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Определяет, какие из 3 опциональных блоков присутствуют в загруженном backup:
    1. Куки / API-ключ Playerok
    2. Прокси Playerok
    3. Настройки Telegram (авторизованные пользователи и прокси/подключение TG; токен бота никогда не переносится)
    """
    info: dict[str, Any] = {
        "has_playerok_auth": False,
        "playerok_auth_kind": "",
        "has_playerok_proxy": False,
        "has_telegram_settings": False,
        "telegram_users_count": 0,
        "has_telegram_proxy": False,
    }
    bot_settings = payload.get("bot_settings") if isinstance(payload, dict) else None
    if not isinstance(bot_settings, dict):
        return info
    cfg_entry = bot_settings.get(_CONFIG_REL_PATH)
    if not isinstance(cfg_entry, dict):
        return info
    try:
        cfg = json.loads(_decode_entry(cfg_entry).decode("utf-8"))
    except Exception:
        return info
    if not isinstance(cfg, dict):
        return info

    pl = cfg.get("playerok")
    pl_api = pl.get("api") if isinstance(pl, dict) else None
    if isinstance(pl_api, dict):
        has_api_key = bool(str(pl_api.get("api_key") or "").strip())
        has_cookies = bool(str(pl_api.get("cookies") or "").strip() or str(pl_api.get("token") or "").strip())
        if has_api_key:
            info["has_playerok_auth"] = True
            info["playerok_auth_kind"] = "api_key"
        elif has_cookies:
            info["has_playerok_auth"] = True
            info["playerok_auth_kind"] = "cookies"
        info["has_playerok_proxy"] = bool(str(pl_api.get("proxy") or "").strip())

    tg = cfg.get("telegram")
    if isinstance(tg, dict):
        tg_bot = tg.get("bot") if isinstance(tg.get("bot"), dict) else {}
        tg_api = tg.get("api") if isinstance(tg.get("api"), dict) else {}
        users = _normalize_signed_users(tg_bot.get("signed_users"))
        has_tg_proxy = bool(
            str(tg_api.get("proxy") or "").strip()
            or str(tg_api.get("custom_api_url") or "").strip()
        )
        has_tg_mode = bool(str(tg_api.get("mode") or "").strip())
        has_tg_password = bool(str(tg_bot.get("password") or "").strip())
        info["telegram_users_count"] = len(users)
        info["has_telegram_proxy"] = has_tg_proxy
        info["has_telegram_settings"] = bool(users or has_tg_proxy or has_tg_mode or has_tg_password)

    return info


def _strip_machine_specific_sections(entry: dict[str, str]) -> dict[str, str]:
    """
    При выгрузке всегда удаляем токен Telegram-бота (telegram.api.token).
    Авторизованных пользователей, прокси Telegram и параметры Playerok оставляем в backup,
    чтобы при загрузке пользователь мог сам выбрать, что из этого переносить.
    """
    config = json.loads(_decode_entry(entry).decode("utf-8"))
    if isinstance(config, dict):
        tg = config.get("telegram")
        if isinstance(tg, dict):
            tg_api = tg.get("api")
            if isinstance(tg_api, dict):
                tg_api.pop("token", None)
    return {"encoding": "utf-8", "content": json.dumps(config, ensure_ascii=False, indent=4)}


def _preserve_machine_specific_sections(
    entry: dict[str, str],
    restore_options: BackupRestoreOptions | None = None,
    *,
    actor_user_id: int | None = None,
) -> dict[str, str]:
    options = restore_options if isinstance(restore_options, BackupRestoreOptions) else BackupRestoreOptions()
    incoming = json.loads(_decode_entry(entry).decode("utf-8"))
    if not isinstance(incoming, dict):
        return entry
    try:
        with open(paths.CONFIG_FILE, "r", encoding="utf-8") as f:
            current = json.load(f)
    except (OSError, ValueError):
        current = {}
    if not isinstance(current, dict):
        current = {}

    # Сохраняем код активации текущего бота, если он уже задан
    cur_activation = str(current.get("activation_code") or "").strip()
    if cur_activation:
        incoming["activation_code"] = current["activation_code"]

    # --- 1 & 2. Playerok auth (куки / API-ключ) и прокси Playerok ---
    current_pl = current.get("playerok") if isinstance(current.get("playerok"), dict) else {}
    current_api = current_pl.get("api") if isinstance(current_pl.get("api"), dict) else {}

    incoming_pl = incoming.get("playerok")
    if not isinstance(incoming_pl, dict):
        incoming_pl = {}
        incoming["playerok"] = incoming_pl
    incoming_api = incoming_pl.get("api")
    if not isinstance(incoming_api, dict):
        incoming_api = {}
        incoming_pl["api"] = incoming_api

    backup_has_pl_auth = any(
        str(incoming_api.get(field) or "").strip()
        for field in ("api_key", "cookies", "token")
    )
    if not (options.transfer_playerok_auth and backup_has_pl_auth):
        for field in _PLAYEROK_AUTH_FIELDS:
            if field in current_api:
                incoming_api[field] = current_api[field]
            else:
                incoming_api.pop(field, None)
    else:
        # Гарантируем, что при переносе auth из backup отсутствующие поля не унаследуются
        for field in _PLAYEROK_AUTH_FIELDS:
            incoming_api.setdefault(field, "")

    backup_has_pl_proxy = bool(str(incoming_api.get("proxy") or "").strip())
    if not (options.transfer_playerok_proxy and backup_has_pl_proxy):
        for field in _PLAYEROK_PROXY_FIELDS:
            if field in current_api:
                incoming_api[field] = current_api[field]
            else:
                incoming_api.pop(field, None)

    # --- 3. Настройки Telegram (авторизованные пользователи и прокси/подключение TG; токен бота НИКОГДА не переносится) ---
    current_tg = copy.deepcopy(current["telegram"]) if isinstance(current.get("telegram"), dict) else None
    incoming_tg = incoming.get("telegram") if isinstance(incoming.get("telegram"), dict) else None

    if not options.transfer_telegram_settings or incoming_tg is None:
        if current_tg is not None:
            incoming["telegram"] = current_tg
        else:
            incoming.pop("telegram", None)
    else:
        merged_tg: dict[str, Any] = copy.deepcopy(current_tg) if isinstance(current_tg, dict) else {}
        current_tg_api = (
            current_tg.get("api")
            if isinstance(current_tg, dict) and isinstance(current_tg.get("api"), dict)
            else {}
        )
        has_current_token = "token" in current_tg_api
        current_token_val = current_tg_api.get("token")

        incoming_tg_api = incoming_tg.get("api") if isinstance(incoming_tg.get("api"), dict) else {}
        has_backup_tg_conn = bool(
            str(incoming_tg_api.get("proxy") or "").strip()
            or str(incoming_tg_api.get("custom_api_url") or "").strip()
            or str(incoming_tg_api.get("mode") or "").strip()
        )
        if has_backup_tg_conn:
            merged_api = merged_tg.get("api")
            if not isinstance(merged_api, dict):
                merged_api = {}
                merged_tg["api"] = merged_api
            for field in _TELEGRAM_CONNECTION_FIELDS:
                if field in incoming_tg_api:
                    merged_api[field] = incoming_tg_api[field]

        # Токен Telegram-бота жёстко сохраняем локальным (никогда не берём из backup)
        if has_current_token:
            merged_api = merged_tg.get("api")
            if not isinstance(merged_api, dict):
                merged_api = {}
                merged_tg["api"] = merged_api
            merged_api["token"] = current_token_val
        elif isinstance(merged_tg.get("api"), dict):
            merged_tg["api"].pop("token", None)

        incoming_tg_bot = incoming_tg.get("bot") if isinstance(incoming_tg.get("bot"), dict) else {}
        if incoming_tg_bot:
            merged_bot = merged_tg.get("bot")
            if not isinstance(merged_bot, dict):
                merged_bot = {}
                merged_tg["bot"] = merged_bot
            incoming_users = _normalize_signed_users(incoming_tg_bot.get("signed_users"))
            if incoming_users:
                if actor_user_id is not None:
                    try:
                        actor_int = int(actor_user_id)
                        if actor_int not in incoming_users:
                            incoming_users.append(actor_int)
                    except (TypeError, ValueError):
                        pass
                merged_bot["signed_users"] = incoming_users
            if "password_auth_enabled" in incoming_tg_bot:
                merged_bot["password_auth_enabled"] = bool(incoming_tg_bot["password_auth_enabled"])
            if str(incoming_tg_bot.get("password") or "").strip():
                merged_bot["password"] = incoming_tg_bot["password"]

        incoming["telegram"] = merged_tg

    return {"encoding": "utf-8", "content": json.dumps(incoming, ensure_ascii=False, indent=4)}


def _is_chat_image(rel_path: str) -> bool:
    return rel_path.replace("\\", "/").startswith(_CHAT_IMAGES_PREFIX)


def _to_int(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _strip_chat_images_from_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Возвращает копию payload без картинок chat_images/ (с обновлённой meta)."""
    ensure_valid_backup_payload(payload)
    orig_settings = payload["bot_settings"]
    filtered_settings: dict[str, dict[str, str]] = {}
    excluded = _to_int((payload.get("meta") or {}).get("chat_images_excluded"))
    for rel_path, entry in orig_settings.items():
        if _is_chat_image(rel_path):
            excluded += 1
            continue
        filtered_settings[rel_path] = entry

    orig_meta = dict(payload.get("meta") or {})
    orig_meta["bot_settings_files"] = len(filtered_settings)
    orig_meta["chat_images"] = 0
    orig_meta["chat_images_excluded"] = excluded
    return {
        "schema": payload["schema"],
        "version": payload["version"],
        "created_at": payload.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "bot_settings": filtered_settings,
        "plugins_storage": payload["plugins_storage"],
        "meta": orig_meta,
    }


def create_backup_payload(include_images: bool = True) -> dict[str, Any]:
    """
    Собирает backup. include_images=False — без картинок для чатов
    (ссылки на них в настройках остаются, в meta пишется, сколько картинок исключено).
    """
    bot_settings: dict[str, dict[str, str]] = {}
    plugin_storage: dict[str, dict[str, dict[str, str]]] = {}
    images_included = 0
    images_excluded = 0

    for rel_path, abs_path in _iter_scope_files(paths.BOT_SETTINGS_DIR, _BOT_SETTINGS_EXCLUDED_EXTENSIONS):
        if _is_chat_image(rel_path):
            if not include_images:
                images_excluded += 1
                continue
            images_included += 1
        bot_settings[rel_path] = _serialize_file(abs_path)
    if _CONFIG_REL_PATH in bot_settings:
        bot_settings[_CONFIG_REL_PATH] = _strip_machine_specific_sections(bot_settings[_CONFIG_REL_PATH])

    plugins_root = os.path.join(paths.STORAGE_DIR, "plugins")
    os.makedirs(plugins_root, exist_ok=True)
    plugin_entries = sorted(
        [entry for entry in os.scandir(plugins_root) if entry.is_dir()],
        key=lambda entry: entry.name.lower(),
    )

    excluded_logs = 0
    plugin_file_count = 0
    for plugin_entry in plugin_entries:
        plugin_name = plugin_entry.name
        plugin_files: dict[str, dict[str, str]] = {}
        for rel_path, abs_path in _iter_scope_files(plugin_entry.path, _PLUGIN_EXCLUDED_EXTENSIONS):
            plugin_files[rel_path] = _serialize_file(abs_path)
            plugin_file_count += 1

        # Count excluded logs for metadata/debugging.
        for _, _, files in os.walk(plugin_entry.path):
            for filename in files:
                if os.path.splitext(filename)[1].lower() in _PLUGIN_EXCLUDED_EXTENSIONS:
                    excluded_logs += 1

        plugin_storage[plugin_name] = plugin_files

    payload: dict[str, Any] = {
        "schema": BACKUP_SCHEMA,
        "version": BACKUP_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "bot_settings": bot_settings,
        "plugins_storage": plugin_storage,
        "meta": {
            "bot_settings_files": len(bot_settings),
            "plugin_folders": len(plugin_storage),
            "plugin_files": plugin_file_count,
            "excluded_logs": excluded_logs,
            "chat_images": images_included,
            "chat_images_excluded": images_excluded,
        },
    }
    return payload


def save_backup_payload_to_zip(
    payload: dict[str, Any],
    prefix: str = "seal_config_backup",
    *,
    output_path: str | None = None,
) -> str:
    """
    Сохраняет backup в компактный ZIP-архив (формат v2 без потерь):
    файлы и картинки кладутся в бинарном виде (без +33% от base64), а JSON сжимается DEFLATE.
    """
    ensure_valid_backup_payload(payload)

    bot_settings: dict[str, dict[str, str]] = payload["bot_settings"]
    plugins_storage: dict[str, dict[str, dict[str, str]]] = payload["plugins_storage"]
    manifest = {
        "schema": BACKUP_SCHEMA,
        "version": BACKUP_ZIP_VERSION,
        "created_at": payload.get("created_at") or datetime.now(timezone.utc).isoformat(),
        "plugin_folders": sorted(plugins_storage.keys()),
        "meta": payload.get("meta") if isinstance(payload.get("meta"), dict) else {},
    }

    if output_path is not None:
        out_abs = os.path.abspath(output_path)
        os.makedirs(os.path.dirname(out_abs) or ".", exist_ok=True)
        fd, temp_path = tempfile.mkstemp(prefix=".cfg_backup_zip_", suffix=".zip", dir=os.path.dirname(out_abs) or ".")
    else:
        target_dir = os.path.join(paths.CACHE_DIR, "config_backups")
        os.makedirs(target_dir, exist_ok=True)
        ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        fd, temp_path = tempfile.mkstemp(prefix=f"{prefix}_{ts}_", suffix=".zip", dir=target_dir)
        out_abs = None

    try:
        with os.fdopen(fd, "wb") as raw_file:
            with zipfile.ZipFile(raw_file, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.writestr(BACKUP_ZIP_MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"))
                for rel_path in sorted(bot_settings.keys()):
                    norm = _normalize_rel_path(rel_path)
                    zf.writestr(f"bot_settings/{norm}", _decode_entry(bot_settings[rel_path]))
                for plugin_name in sorted(plugins_storage.keys()):
                    files_map = plugins_storage[plugin_name]
                    for rel_path in sorted(files_map.keys()):
                        norm = _normalize_rel_path(rel_path)
                        zf.writestr(f"storage/plugins/{plugin_name}/{norm}", _decode_entry(files_map[rel_path]))
            raw_file.flush()
            os.fsync(raw_file.fileno())
        if out_abs is not None:
            os.replace(temp_path, out_abs)
            return out_abs
        return temp_path
    except Exception:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass
        raise


def export_backup_files(
    prefix: str = "seal_config_backup",
    limit: int = TELEGRAM_BOT_DOWNLOAD_LIMIT,
    upload_limit: int = TELEGRAM_BOT_UPLOAD_LIMIT,
) -> BackupExportResult:
    """
    Формирует файлы для выгрузки backup:
    - если обычный `.json` укладывается в ``limit`` (20 МБ) — возвращает только `.json`;
    - если `.json` больше ``limit`` (20 МБ) — упаковывает в компактный `.zip` (без +33% base64),
      а если даже `.zip` с картинками > 20 МБ — пересобирает `.zip` без картинок; при этом
      возвращает **и `.zip`, и `.json`** (если `.json` с картинками > 50 МБ лимита отправки Telegram,
      дополнительный `.json` собирается без картинок).
    """
    full_payload = create_backup_payload(include_images=True)
    json_path = save_backup_payload_to_file(full_payload, prefix)
    json_size = os.path.getsize(json_path)

    if json_size <= limit:
        return BackupExportResult(
            primary_path=json_path,
            primary_payload=full_payload,
            primary_is_zip=False,
        )

    # .json > 20 МБ: пакуем в компактный .zip и отдаём пользователю И архив, И .json
    zip_payload = full_payload
    zip_path = save_backup_payload_to_zip(zip_payload, prefix)
    no_images_payload: dict[str, Any] | None = None

    if os.path.getsize(zip_path) > limit and _to_int(full_payload.get("meta", {}).get("chat_images")):
        try:
            os.remove(zip_path)
        except OSError:
            pass
        no_images_payload = _strip_chat_images_from_payload(full_payload)
        zip_payload = no_images_payload
        zip_path = save_backup_payload_to_zip(zip_payload, prefix)

    extra_json_path: str | None = json_path
    extra_json_payload: dict[str, Any] | None = full_payload
    if json_size > upload_limit:
        try:
            os.remove(json_path)
        except OSError:
            pass
        if no_images_payload is None and _to_int(full_payload.get("meta", {}).get("chat_images")):
            no_images_payload = _strip_chat_images_from_payload(full_payload)
        if no_images_payload is not None:
            alt_json_path = save_backup_payload_to_file(no_images_payload, prefix)
            if os.path.getsize(alt_json_path) <= upload_limit:
                extra_json_path = alt_json_path
                extra_json_payload = no_images_payload
            else:
                try:
                    os.remove(alt_json_path)
                except OSError:
                    pass
                extra_json_path = None
                extra_json_payload = None
        else:
            extra_json_path = None
            extra_json_payload = None

    return BackupExportResult(
        primary_path=zip_path,
        primary_payload=zip_payload,
        primary_is_zip=True,
        extra_json_path=extra_json_path,
        extra_json_payload=extra_json_payload,
    )


def save_backup_within_limit(prefix: str = "seal_config_backup",
                             limit: int = TELEGRAM_BOT_DOWNLOAD_LIMIT) -> tuple[str, dict[str, Any]]:
    """
    Совместимая обёртка: сохраняет основной backup-файл (`.json`, либо `.zip`, если `.json` > 20 МБ).
    Возвращает путь к основному файлу и его payload.
    """
    exported = export_backup_files(prefix=prefix, limit=limit)
    if exported.extra_json_path and os.path.exists(exported.extra_json_path):
        try:
            os.remove(exported.extra_json_path)
        except OSError:
            pass
    return exported.primary_path, exported.primary_payload


def backup_images_excluded(payload: dict[str, Any]) -> int:
    """Сколько картинок для чатов не вошло в backup из-за размера."""
    meta = payload.get("meta") if isinstance(payload, dict) else None
    return _to_int(meta.get("chat_images_excluded")) if isinstance(meta, dict) else 0


def _read_stream_bounded(stream: Any, remaining_budget: int) -> bytes:
    chunks: list[bytes] = []
    read_total = 0
    while True:
        chunk = stream.read(65536)
        if not chunk:
            break
        read_total += len(chunk)
        if read_total > remaining_budget:
            raise ValueError(
                f"Распакованный backup превышает безопасный лимит "
                f"({MAX_BACKUP_UNCOMPRESSED_BYTES // (1024 * 1024)} МБ)."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_json_bytes(raw_bytes: bytes) -> dict[str, Any]:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as e:
        raise ValueError("Backup file must be UTF-8 JSON") from e

    try:
        payload = json.loads(text)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON format: {e}") from e

    if not isinstance(payload, dict):
        raise ValueError("Backup root must be a JSON object")
    return payload


def _parse_zip_parts(raw_name: str) -> tuple[str, ...]:
    normalized = str(raw_name or "").replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~"):
        raise ValueError(f"Unsafe absolute path in backup ZIP: {raw_name!r}")
    parts = PurePosixPath(normalized).parts
    if not parts:
        return ()
    if ":" in parts[0] or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Unsafe path in backup ZIP: {raw_name!r}")
    return parts


def _load_backup_from_zip(raw_bytes: bytes) -> dict[str, Any]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw_bytes), "r")
    except zipfile.BadZipFile as e:
        raise ValueError("Некорректный ZIP-архив backup") from e

    with zf:
        entries: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            mode_bits = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode_bits):
                raise ValueError("ZIP-архив backup не должен содержать символические ссылки")
            parts = _parse_zip_parts(info.filename)
            if not parts or "__MACOSX" in parts or parts[-1] in {".DS_Store", "Thumbs.db"}:
                continue
            entries.append((info, parts))
            if len(entries) > MAX_BACKUP_ARCHIVE_FILES:
                raise ValueError(f"Слишком много файлов в ZIP-архиве backup (лимит: {MAX_BACKUP_ARCHIVE_FILES})")

        if not entries:
            raise ValueError("ZIP-архив backup пустой")

        by_path = {parts: info for info, parts in entries}
        remaining = MAX_BACKUP_UNCOMPRESSED_BYTES

        # Вариант 1: нативный Seal ZIP-backup v2 (manifest.json + bot_settings/ + storage/plugins/)
        manifest_info = by_path.get((BACKUP_ZIP_MANIFEST,))
        if manifest_info is not None:
            with zf.open(manifest_info, "r") as mf:
                manifest_bytes = _read_stream_bounded(mf, remaining)
            remaining -= len(manifest_bytes)
            manifest = _parse_json_bytes(manifest_bytes)
            if manifest.get("schema") != BACKUP_SCHEMA:
                raise ValueError(f"Unsupported backup schema: {manifest.get('schema')!r}")
            if manifest.get("version") != BACKUP_ZIP_VERSION:
                raise ValueError(f"Unsupported ZIP backup version: {manifest.get('version')!r}")

            bot_settings: dict[str, dict[str, str]] = {}
            plugins_storage: dict[str, dict[str, dict[str, str]]] = {}

            declared_plugins = manifest.get("plugin_folders")
            if isinstance(declared_plugins, list):
                for raw_pname in declared_plugins:
                    if isinstance(raw_pname, str) and raw_pname.strip() and "/" not in raw_pname and "\\" not in raw_pname:
                        plugins_storage.setdefault(raw_pname, {})

            for info, parts in entries:
                if parts == (BACKUP_ZIP_MANIFEST,):
                    continue
                if len(parts) >= 2 and parts[0] == "bot_settings":
                    rel_path = "/".join(parts[1:])
                    if not _is_safe_relative_path(rel_path):
                        raise ValueError(f"Unsafe bot_settings path: {rel_path!r}")
                    with zf.open(info, "r") as fh:
                        data = _read_stream_bounded(fh, remaining)
                    remaining -= len(data)
                    bot_settings[rel_path] = _serialize_bytes(data)
                elif len(parts) >= 4 and parts[0] == "storage" and parts[1] == "plugins":
                    plugin_name = parts[2]
                    rel_path = "/".join(parts[3:])
                    if not _is_safe_relative_path(rel_path):
                        raise ValueError(f"Unsafe plugins_storage path: {plugin_name}/{rel_path}")
                    with zf.open(info, "r") as fh:
                        data = _read_stream_bounded(fh, remaining)
                    remaining -= len(data)
                    plugins_storage.setdefault(plugin_name, {})[rel_path] = _serialize_bytes(data)
                else:
                    raise ValueError(f"Неожиданный файл в ZIP backup: {'/'.join(parts)}")

            meta = dict(manifest.get("meta") or {}) if isinstance(manifest.get("meta"), dict) else {}
            meta.setdefault("bot_settings_files", len(bot_settings))
            meta.setdefault("plugin_folders", len(plugins_storage))
            meta.setdefault("plugin_files", sum(len(fm) for fm in plugins_storage.values()))
            return {
                "schema": BACKUP_SCHEMA,
                "version": BACKUP_VERSION,
                "created_at": manifest.get("created_at") or datetime.now(timezone.utc).isoformat(),
                "bot_settings": bot_settings,
                "plugins_storage": plugins_storage,
                "meta": meta,
            }

        # Вариант 2: вручную запакованный в ZIP старый .json backup (один .json файл внутри архива)
        json_entries = [(info, parts) for info, parts in entries if parts[-1].lower().endswith(".json")]
        if len(json_entries) == 1:
            info, _ = json_entries[0]
            with zf.open(info, "r") as jf:
                json_bytes = _read_stream_bounded(jf, remaining)
            return _parse_json_bytes(json_bytes)

        raise ValueError(
            "В ZIP-архиве не найден backup: ожидается архив Seal (manifest.json) "
            "или один .json файл backup внутри архива."
        )


def load_backup_payload(raw_bytes: bytes) -> dict[str, Any]:
    """
    Читает backup из байтов. Автоматически поддерживает:
    - обычный `.json` (v1);
    - gzip-сжатый `.json.gz` / `.gz`;
    - нативный `.zip` (v2) или `.zip` с вложенным `.json` backup.
    """
    if not raw_bytes:
        raise ValueError("Файл backup пустой")

    # GZIP magic bytes (\x1f\x8b)
    if raw_bytes[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes), mode="rb") as gf:
                decompressed = _read_stream_bounded(gf, MAX_BACKUP_UNCOMPRESSED_BYTES)
        except ValueError:
            raise
        except Exception as e:
            raise ValueError(f"Некорректный GZIP backup: {e}") from e
        return _parse_json_bytes(decompressed)

    # ZIP magic bytes (PK\x03\x04 / PK\x05\x06)
    if raw_bytes[:4] in (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08"):
        return _load_backup_from_zip(raw_bytes)

    return _parse_json_bytes(raw_bytes)


def validate_backup_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    try:
        ensure_valid_backup_payload(payload)
        return True, ""
    except Exception as e:
        return False, str(e)


def ensure_valid_backup_payload(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict):
        raise ValueError("Backup root must be an object")

    schema = payload.get("schema")
    version = payload.get("version")
    if schema != BACKUP_SCHEMA:
        raise ValueError(f"Unsupported backup schema: {schema!r}")
    if version != BACKUP_VERSION:
        raise ValueError(f"Unsupported backup version: {version!r}")

    bot_settings = payload.get("bot_settings")
    plugins_storage = payload.get("plugins_storage")

    if not isinstance(bot_settings, dict):
        raise ValueError("`bot_settings` must be an object")
    if not isinstance(plugins_storage, dict):
        raise ValueError("`plugins_storage` must be an object")

    for rel_path, entry in bot_settings.items():
        if not _is_safe_relative_path(rel_path):
            raise ValueError(f"Unsafe bot_settings path: {rel_path!r}")
        _validate_entry(entry, f"bot_settings/{rel_path}")

    for plugin_name, files_map in plugins_storage.items():
        if not isinstance(plugin_name, str) or not plugin_name.strip():
            raise ValueError("Plugin folder name must be a non-empty string")
        if "/" in plugin_name or "\\" in plugin_name:
            raise ValueError(f"Plugin folder must be first-level only: {plugin_name!r}")
        if not isinstance(files_map, dict):
            raise ValueError(f"plugins_storage/{plugin_name}: value must be an object")

        for rel_path, entry in files_map.items():
            if not _is_safe_relative_path(rel_path):
                raise ValueError(f"Unsafe plugins_storage path: {plugin_name}/{rel_path}")
            _validate_entry(entry, f"plugins_storage/{plugin_name}/{rel_path}")


def backup_summary(payload: dict[str, Any]) -> dict[str, int]:
    bot_settings = payload.get("bot_settings", {})
    plugins_storage = payload.get("plugins_storage", {})
    plugin_files = 0
    for files_map in plugins_storage.values():
        if isinstance(files_map, dict):
            plugin_files += len(files_map)

    return {
        "bot_settings_files": len(bot_settings) if isinstance(bot_settings, dict) else 0,
        "plugin_folders": len(plugins_storage) if isinstance(plugins_storage, dict) else 0,
        "plugin_files": plugin_files,
    }


def format_backup_summary(payload: dict[str, Any]) -> str:
    summary = backup_summary(payload)
    text = (
        f"⚙️ Файлов в <code>bot_settings</code>: <b>{summary['bot_settings_files']}</b>\n"
        f"🧩 Папок плагинов: <b>{summary['plugin_folders']}</b>\n"
        f"📄 Файлов плагинов: <b>{summary['plugin_files']}</b>"
    )
    bot_settings = payload.get("bot_settings", {}) if isinstance(payload, dict) else {}
    images = sum(1 for rel_path in bot_settings if _is_chat_image(rel_path)) if isinstance(bot_settings, dict) else 0
    excluded = backup_images_excluded(payload)
    if excluded:
        text += (
            f"\n🖼 Картинки для чатов <b>не включены</b> ({excluded} шт.): с ними архив был бы больше 20 МБ "
            "и не загрузился бы обратно через бота. При восстановлении картинки, которые уже есть в боте, сохранятся."
        )
    elif images:
        text += f"\n🖼 Картинок для чатов: <b>{images}</b>"
    return text


def save_backup_payload_to_file(payload: dict[str, Any], prefix: str = "seal_config_backup") -> str:
    ensure_valid_backup_payload(payload)

    target_dir = os.path.join(paths.CACHE_DIR, "config_backups")
    os.makedirs(target_dir, exist_ok=True)

    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    fd, temp_path = tempfile.mkstemp(prefix=f"{prefix}_{ts}_", suffix=".json", dir=target_dir)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        return temp_path
    except Exception:
        if os.path.exists(temp_path):
            os.remove(temp_path)
        raise


def convert_backup_json_to_zip(
    input_path: str,
    output_path: str | None = None,
    *,
    include_images: bool = True,
) -> tuple[str, int, int]:
    """
    Конвертирует уже выгруженный `.json` (или `.json.gz`) backup в компактный нативный `.zip` (v2)
    без оверхеда base64, чтобы он влез в 20 МБ лимит Telegram.
    Возвращает ``(output_zip_path, original_size_bytes, zip_size_bytes)``.
    """
    in_abs = os.path.abspath(input_path)
    with open(in_abs, "rb") as f:
        raw_bytes = f.read()
    orig_size = len(raw_bytes)
    payload = load_backup_payload(raw_bytes)
    ensure_valid_backup_payload(payload)

    if not include_images:
        payload = _strip_chat_images_from_payload(payload)

    if output_path is None:
        base = in_abs
        for suffix in (".json.gz", ".json", ".gz"):
            if base.lower().endswith(suffix):
                base = base[: -len(suffix)]
                break
        suffix_tag = "_no_images" if not include_images else ""
        output_path = f"{base}{suffix_tag}.zip"

    out_zip = save_backup_payload_to_zip(payload, output_path=output_path)
    return out_zip, orig_size, os.path.getsize(out_zip)


def apply_backup_payload(
    payload: dict[str, Any],
    restore_options: BackupRestoreOptions | None = None,
    *,
    actor_user_id: int | None = None,
) -> None:
    ensure_valid_backup_payload(payload)

    bot_settings_payload: dict[str, dict[str, str]] = payload["bot_settings"]
    plugins_payload: dict[str, dict[str, dict[str, str]]] = payload["plugins_storage"]
    if _CONFIG_REL_PATH in bot_settings_payload:
        bot_settings_payload = dict(bot_settings_payload)
        bot_settings_payload[_CONFIG_REL_PATH] = _preserve_machine_specific_sections(
            bot_settings_payload[_CONFIG_REL_PATH],
            restore_options=restore_options,
            actor_user_id=actor_user_id,
        )

    # Sync bot_settings scope.
    bot_settings_root = paths.BOT_SETTINGS_DIR
    os.makedirs(bot_settings_root, exist_ok=True)
    existing_bot_files = {rel for rel, _ in _iter_scope_files(bot_settings_root, _BOT_SETTINGS_EXCLUDED_EXTENSIONS)}
    target_bot_files = set(bot_settings_payload.keys())

    # Backup без картинок (не влезли в 20 МБ) не должен стирать картинки, которые уже есть в боте
    keep_images = backup_images_excluded(payload) > 0
    for rel_path in sorted(existing_bot_files - target_bot_files):
        if rel_path == _CONFIG_REL_PATH:
            continue
        if keep_images and _is_chat_image(rel_path):
            continue
        _safe_remove_file(_resolve_path_inside_root(bot_settings_root, rel_path))

    for rel_path, entry in bot_settings_payload.items():
        raw_data = _decode_entry(entry)
        _write_file_atomic(_resolve_path_inside_root(bot_settings_root, rel_path), raw_data)

    _cleanup_empty_dirs(bot_settings_root)

    # Sync plugins storage by first-level folder names.
    plugins_root = os.path.join(paths.STORAGE_DIR, "plugins")
    os.makedirs(plugins_root, exist_ok=True)

    existing_plugin_dirs = {
        entry.name: entry.path
        for entry in os.scandir(plugins_root)
        if entry.is_dir()
    }
    target_plugin_dirs = set(plugins_payload.keys())

    # For removed plugins: remove only data scope (logs are intentionally untouched).
    for plugin_name in sorted(set(existing_plugin_dirs.keys()) - target_plugin_dirs):
        plugin_path = existing_plugin_dirs[plugin_name]
        existing_data_files = [rel for rel, _ in _iter_scope_files(plugin_path, _PLUGIN_EXCLUDED_EXTENSIONS)]
        for rel_path in existing_data_files:
            _safe_remove_file(_resolve_path_inside_root(plugin_path, rel_path))
        _cleanup_empty_dirs(plugin_path)
        try:
            if os.path.isdir(plugin_path) and not os.listdir(plugin_path):
                os.rmdir(plugin_path)
        except OSError:
            pass

    for plugin_name, files_map in plugins_payload.items():
        plugin_root = os.path.join(plugins_root, plugin_name)
        os.makedirs(plugin_root, exist_ok=True)

        existing_data_files = {rel for rel, _ in _iter_scope_files(plugin_root, _PLUGIN_EXCLUDED_EXTENSIONS)}
        target_data_files = set(files_map.keys())

        for rel_path in sorted(existing_data_files - target_data_files):
            _safe_remove_file(_resolve_path_inside_root(plugin_root, rel_path))

        for rel_path, entry in files_map.items():
            raw_data = _decode_entry(entry)
            _write_file_atomic(_resolve_path_inside_root(plugin_root, rel_path), raw_data)

        _cleanup_empty_dirs(plugin_root)


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="python -m core.config_backup",
        description="Сжимает выгруженный JSON-бэкап Seal Playerok Bot в компактный ZIP (без +33% base64).",
    )
    parser.add_argument("input", help="Путь к файлу .json (или .json.gz) backup")
    parser.add_argument("output", nargs="?", default=None, help="Путь к итоговому .zip (необязательно)")
    parser.add_argument(
        "--no-images",
        action="store_true",
        help="Исключить картинки chat_images/ (если даже сжатый ZIP больше 20 МБ)",
    )
    args = parser.parse_args(argv)

    out_zip, orig_size, zip_size = convert_backup_json_to_zip(
        args.input,
        args.output,
        include_images=not args.no_images,
    )
    orig_mb = orig_size / (1000 * 1000)
    zip_mb = zip_size / (1000 * 1000)
    print(f"Исходный файл: {orig_mb:.2f} МБ")
    print(f"Сжатый архив:  {zip_mb:.2f} МБ -> {out_zip}")
    if zip_size <= TELEGRAM_BOT_DOWNLOAD_LIMIT:
        print("OK: архив укладывается в лимит Telegram (20 МБ) — можно загружать в бота.")
    else:
        print("WARNING: архив всё ещё больше 20 МБ. Повторите с флагом --no-images (картинки в боте сохранятся).")
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
