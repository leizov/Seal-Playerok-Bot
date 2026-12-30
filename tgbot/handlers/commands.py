import asyncio
import hashlib
import html
import json
import logging
import os
import platform
import shutil
import socket
import sys
import tempfile
import threading
import time
from datetime import datetime
from urllib.parse import quote
import requests
from aiogram import types, Router, Bot, F
from aiogram.filters import Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import FSInputFile

from __init__ import SKIP_UPDATES, VERSION
import paths
from core.config_backup import TELEGRAM_BOT_DOWNLOAD_LIMIT, export_backup_files, format_backup_summary
from settings import Settings as sett
from core.utils import restart as app_restart
from updater import REPO, get_update_status, install_release_update

from .. import templates as templ
from ..helpful import throw_float_message, do_auth


router = Router()
logger = logging.getLogger("seal.telegram.commands")
_PROCESS_START_TS = time.time()

try:
    import psutil  # type: ignore
except Exception:
    psutil = None


_START_BANNER_IMAGE_CANDIDATES = (
    "start_banner.png",
    "start_banner.jpg",
    "start_banner.jpeg",
    "start_banner.webp",
)
_START_BANNER_IMAGE_EXTENSIONS = (".png", ".jpg", ".jpeg", ".webp")
_START_BANNER_MAX_DOWNLOAD_BYTES = 15 * 1024 * 1024
_START_BANNER_DOWNLOAD_RETRY_COOLDOWN = 600.0
_START_BANNER_DOWNLOAD_FAILED_AT: dict[str, float] = {}
_START_BANNER_DOWNLOAD_LOCK = threading.Lock()
_START_BANNER_FILE_ID_CACHE_FILE = os.path.join(paths.BOT_DATA_DIR, "start_banner_file_id_cache.json")
_START_BANNER_FILE_ID_CACHE: dict[str, str] | None = None


def _is_valid_image_bytes(data: bytes) -> bool:
    if not data or len(data) < 12:
        return False
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return True
    if data.startswith(b"\xff\xd8\xff"):
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    if data.startswith((b"GIF87a", b"GIF89a")):
        return True
    return False


def _download_missing_start_banner_sync(target_path: str) -> bool:
    """
    Однократно докачивает отсутствующий стартовый баннер из репозитория GitHub.
    Нужно, в частности, при переходе с версий, где апдейтер пропускал папку bot_images/.
    """
    target_abs = os.path.abspath(target_path)
    if os.path.isfile(target_abs):
        return True

    with _START_BANNER_DOWNLOAD_LOCK:
        if os.path.isfile(target_abs):
            return True

        now = time.monotonic()
        last_failed = _START_BANNER_DOWNLOAD_FAILED_AT.get(target_abs)
        if last_failed is not None and (now - last_failed) < _START_BANNER_DOWNLOAD_RETRY_COOLDOWN:
            return False

        root_abs = os.path.abspath(paths.ROOT_DIR)
        try:
            if os.path.commonpath([root_abs, target_abs]) != root_abs:
                return False
        except ValueError:
            return False

        rel_posix = os.path.relpath(target_abs, root_abs).replace("\\", "/")
        quoted_rel = quote(rel_posix, safe="/")

        candidate_urls: list[str] = []
        version_ref = str(VERSION or "").strip()
        if version_ref:
            candidate_urls.append(
                f"https://raw.githubusercontent.com/{REPO}/{quote(version_ref, safe='')}/{quoted_rel}"
            )
        candidate_urls.append(f"https://raw.githubusercontent.com/{REPO}/main/{quoted_rel}")

        last_error: str | None = None
        for url in candidate_urls:
            try:
                resp = requests.get(url, timeout=(5, 15))
                if resp.status_code != 200:
                    last_error = f"HTTP {resp.status_code}"
                    continue
                content = resp.content or b""
                if len(content) > _START_BANNER_MAX_DOWNLOAD_BYTES:
                    last_error = f"too large ({len(content)} bytes)"
                    continue
                if not _is_valid_image_bytes(content):
                    last_error = "invalid image payload"
                    continue

                target_dir = os.path.dirname(target_abs)
                os.makedirs(target_dir, exist_ok=True)
                fd, tmp_path = tempfile.mkstemp(prefix=".start_banner_", dir=target_dir)
                try:
                    with os.fdopen(fd, "wb") as f:
                        f.write(content)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_path, target_abs)
                finally:
                    if os.path.exists(tmp_path):
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass

                _START_BANNER_DOWNLOAD_FAILED_AT.pop(target_abs, None)
                logger.info(
                    "Стартовый баннер %s отсутствовал локально и был докачан из репозитория.",
                    os.path.basename(target_abs),
                )
                return True
            except Exception as e:
                last_error = str(e)
                continue

        _START_BANNER_DOWNLOAD_FAILED_AT[target_abs] = time.monotonic()
        logger.warning(
            "Не удалось докачать отсутствующий стартовый баннер %s: %s",
            os.path.basename(target_abs),
            last_error or "unknown error",
        )
        return False


def _resolve_start_banner_image_path() -> str | None:
    start_images_dir = getattr(paths, "START_IMAGES_DIR", os.path.join(paths.ROOT_DIR, "start_images"))
    try:
        os.makedirs(start_images_dir, exist_ok=True)
    except Exception as e:
        logger.debug("Не удалось подготовить папку стартовых изображений: %s", e)

    candidates: list[str] = []
    preferred = getattr(paths, "START_BANNER_IMAGE_FILE", None)
    if isinstance(preferred, str) and preferred:
        candidates.append(preferred)

    for file_name in _START_BANNER_IMAGE_CANDIDATES:
        candidate_path = os.path.join(start_images_dir, file_name)
        if candidate_path not in candidates:
            candidates.append(candidate_path)

    for candidate_path in candidates:
        if os.path.isfile(candidate_path):
            return candidate_path

    # Фолбэк: если нужный баннер не найден (например, нет доступа к GitHub),
    # берём любое существующее изображение из папки start_images, чтобы /start не остался без картинки.
    try:
        fallback_files = [
            os.path.join(start_images_dir, name)
            for name in os.listdir(start_images_dir)
            if not name.startswith(".")
            and name.lower().endswith(_START_BANNER_IMAGE_EXTENSIONS)
            and os.path.isfile(os.path.join(start_images_dir, name))
        ]
        if fallback_files:
            fallback_files.sort(key=lambda p: (os.path.getmtime(p), p), reverse=True)
            return fallback_files[0]
    except Exception as e:
        logger.debug("Не удалось подобрать резервный стартовый баннер: %s", e)
    return None


async def _ensure_start_banner_image_path() -> str | None:
    preferred = getattr(paths, "START_BANNER_IMAGE_FILE", None)
    if isinstance(preferred, str) and preferred and not os.path.isfile(preferred):
        try:
            await asyncio.to_thread(_download_missing_start_banner_sync, preferred)
        except Exception as e:
            logger.debug("Ошибка автодокачки стартового баннера: %s", e)
    return _resolve_start_banner_image_path()


def _calc_file_sha256(file_path: str) -> str | None:
    try:
        hasher = hashlib.sha256()
        with open(file_path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                hasher.update(chunk)
        return hasher.hexdigest()
    except Exception as e:
        logger.debug("Не удалось вычислить sha256 для стартового баннера: %s", e)
        return None


def _build_start_banner_signature(file_path: str) -> str | None:
    hash_value = _calc_file_sha256(file_path)
    if hash_value:
        return hash_value

    try:
        stat = os.stat(file_path)
        return f"fallback:{stat.st_size}:{stat.st_mtime_ns}"
    except Exception:
        return None


def _load_start_banner_file_id_cache() -> dict[str, str]:
    global _START_BANNER_FILE_ID_CACHE
    if _START_BANNER_FILE_ID_CACHE is not None:
        return _START_BANNER_FILE_ID_CACHE

    cache: dict[str, str] = {}
    try:
        os.makedirs(paths.BOT_DATA_DIR, exist_ok=True)
    except Exception:
        pass

    try:
        with open(_START_BANNER_FILE_ID_CACHE_FILE, "r", encoding="utf-8") as f:
            payload = json.load(f)
    except FileNotFoundError:
        payload = {}
    except Exception as e:
        logger.debug("Не удалось прочитать кэш file_id стартового баннера: %s", e)
        payload = {}

    entries = payload.get("entries") if isinstance(payload, dict) else {}
    if isinstance(entries, dict):
        for key, value in entries.items():
            if isinstance(key, str) and key and isinstance(value, str) and value:
                cache[key] = value

    _START_BANNER_FILE_ID_CACHE = cache
    return cache


def _save_start_banner_file_id_cache(cache: dict[str, str]) -> None:
    global _START_BANNER_FILE_ID_CACHE
    _START_BANNER_FILE_ID_CACHE = dict(cache)

    payload = {
        "entries": cache,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    temp_path = f"{_START_BANNER_FILE_ID_CACHE_FILE}.tmp"

    try:
        with open(temp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(temp_path, _START_BANNER_FILE_ID_CACHE_FILE)
    except Exception as e:
        logger.debug("Не удалось сохранить кэш file_id стартового баннера: %s", e)
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except Exception:
            pass


def _get_cached_start_banner_file_id(file_path: str) -> tuple[str | None, str | None]:
    signature = _build_start_banner_signature(file_path)
    if not signature:
        return None, None

    cache = _load_start_banner_file_id_cache()
    return signature, cache.get(signature)


def _cache_start_banner_file_id(signature: str | None, file_id: str | None) -> None:
    if not signature or not file_id:
        return

    cache = _load_start_banner_file_id_cache()
    if cache.get(signature) == file_id:
        return

    cache[signature] = file_id
    _save_start_banner_file_id_cache(cache)


async def warmup_start_banner_file_id_cache(bot: Bot, signed_user_ids: list[int] | list[str] | None = None) -> bool:
    """
    Прогревает кэш file_id стартового баннера при запуске бота.
    Возвращает True, если кэш уже был готов или успешно прогрет.
    """
    start_banner_path = await _ensure_start_banner_image_path()
    if not start_banner_path:
        return False

    signature, cached_file_id = _get_cached_start_banner_file_id(start_banner_path)
    if signature and cached_file_id:
        return True

    if not bot:
        return False

    user_ids = []
    for raw_user_id in signed_user_ids or []:
        try:
            user_id = int(raw_user_id)
        except Exception:
            continue
        if user_id not in user_ids:
            user_ids.append(user_id)

    if not user_ids:
        return False

    for user_id in user_ids:
        try:
            temp_message = await bot.send_photo(
                chat_id=user_id,
                photo=FSInputFile(start_banner_path),
                disable_notification=True,
            )
            photo_sizes = getattr(temp_message, "photo", None) or []
            if not photo_sizes:
                continue

            uploaded_file_id = getattr(photo_sizes[-1], "file_id", None)
            if isinstance(uploaded_file_id, str) and uploaded_file_id:
                _cache_start_banner_file_id(signature, uploaded_file_id)
                try:
                    await bot.delete_message(chat_id=user_id, message_id=temp_message.message_id)
                except Exception:
                    pass
                return True
        except Exception as e:
            logger.debug("Не удалось прогреть кэш стартового баннера для user_id=%s: %s", user_id, e)
            continue

    return False


def _split_long_text(text: str, limit: int = 3500) -> list[str]:
    """
    Делит длинный текст на части для отправки в Telegram.
    """
    text = (text or "").strip()
    if not text:
        return []

    chunks: list[str] = []
    remaining = text

    while remaining:
        if len(remaining) <= limit:
            chunks.append(remaining)
            break

        split_at = remaining.rfind("\n", 0, limit)
        if split_at < 1:
            split_at = remaining.rfind(" ", 0, limit)
        if split_at < 1:
            split_at = limit

        chunks.append(remaining[:split_at].rstrip())
        remaining = remaining[split_at:].lstrip()

    return chunks


def _probe_playerok_account(config: dict):
    """
    Выполняет один реальный запрос к Playerok API и возвращает аккаунт.
    Бросает исключение при ошибке подключения.
    """
    from playerokapi.account import Account

    api_cfg = (config or {}).get("playerok", {}).get("api", {})
    return Account(
        api_key=api_cfg.get("api_key", ""),
        token=api_cfg.get("token", ""),
        cookies=api_cfg.get("cookies", ""),
        user_agent=api_cfg.get("user_agent", ""),
        requests_timeout=api_cfg.get("requests_timeout", 10),
        proxy=api_cfg.get("proxy") or None,
    ).get()


def _safe_int(value, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _health_circles(level: int) -> str:
    normalized = max(1, min(5, _safe_int(level, 5)))
    if normalized >= 5:
        filled = "\U0001F7E2"  # green
    elif normalized >= 3:
        filled = "\U0001F7E0"  # orange
    else:
        filled = "\U0001F534"  # red
    return (filled * normalized) + ("\u26AA" * (5 - normalized))


def _get_playerok_health_snapshot() -> dict:
    try:
        from core.error_stats import get_playerok_connection_health

        health = get_playerok_connection_health()
        if isinstance(health, dict):
            return health
    except Exception as e:
        logger.debug("Не удалось получить health snapshot Playerok: %s", e)

    return {
        "window_minutes": 10,
        "errors_10m": 0,
        "fatal_streak": 0,
        "incident_active": False,
        "level": 5,
        "circles": _health_circles(5),
    }


def _format_playerok_stability_block() -> str:
    health = _get_playerok_health_snapshot()
    window_minutes = max(1, _safe_int(health.get("window_minutes"), 10))
    errors_10m = max(0, _safe_int(health.get("errors_10m"), 0))
    fatal_streak = max(0, _safe_int(health.get("fatal_streak"), 0))
    level = max(1, min(5, _safe_int(health.get("level"), 5)))
    circles = str(health.get("circles") or _health_circles(level))
    incident_text = "Да" if bool(health.get("incident_active")) else "Нет"

    return (
        f"\n\n<b>Стабильность за {window_minutes} минут:</b>\n"
        f"{circles} <b>{level}/5</b>\n"
        f"• Ошибки: <b>{errors_10m}</b>\n"
        f"• Фатальный стрик: <b>{fatal_streak}</b>\n"
        f"• Инцидент: <b>{incident_text}</b>"
    )


def _format_bytes(size_bytes: int | float | None) -> str:
    if size_bytes is None:
        return "н/д"
    try:
        value = float(size_bytes)
    except Exception:
        return "н/д"

    if value < 0:
        return "н/д"

    units = ["Б", "КБ", "МБ", "ГБ", "ТБ", "ПБ"]
    unit_idx = 0
    while value >= 1024 and unit_idx < len(units) - 1:
        value /= 1024
        unit_idx += 1
    return f"{value:.2f} {units[unit_idx]}"


def _safe_percent(used: float | int, total: float | int) -> str:
    try:
        used_f = float(used)
        total_f = float(total)
        if total_f <= 0:
            return "н/д"
        return f"{(used_f / total_f) * 100:.2f}%"
    except Exception:
        return "н/д"


def _get_dir_size(path: str) -> int:
    total = 0
    stack = [path]

    while stack:
        current = stack.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                try:
                    if entry.is_symlink():
                        continue
                    if entry.is_file(follow_symlinks=False):
                        total += entry.stat(follow_symlinks=False).st_size
                    elif entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                except OSError:
                    continue
    return total


def _try_get_system_memory_without_psutil() -> tuple[int, int, int, float] | None:
    if os.name != "nt":
        return None

    try:
        import ctypes
    except Exception:
        return None

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    status = MEMORYSTATUSEX()
    status.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    ok = ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status))
    if not ok:
        return None

    total = int(status.ullTotalPhys)
    available = int(status.ullAvailPhys)
    used = max(0, total - available)
    percent = float(status.dwMemoryLoad)
    return total, used, available, percent


def _build_sys_report() -> str:
    warnings: list[str] = []

    now_text = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except Exception:
        local_ip = "н/д"
        warnings.append("Не удалось определить локальный IP по hostname.")

    os_text = platform.platform(aliased=True)
    process_id = os.getpid()

    ram_used_line = "н/д"
    ram_available_line = "н/д"
    swap_line = "н/д"
    bot_rss = "н/д"
    bot_vms = "н/д"
    bot_mem_percent = "н/д"

    net_sent = "н/д"
    net_recv = "н/д"
    net_packets = "н/д"

    process_threads = "н/д"
    process_files = "н/д"
    process_start_text = datetime.fromtimestamp(_PROCESS_START_TS).strftime("%Y-%m-%d %H:%M:%S")

    if psutil is not None:
        proc = None
        try:
            proc = psutil.Process(process_id)
        except Exception as e:
            warnings.append(f"Не удалось получить объект процесса через psutil: {e}")

        if proc is not None:
            try:
                mem_info = proc.memory_info()
                bot_rss = _format_bytes(mem_info.rss)
                bot_vms = _format_bytes(mem_info.vms)
            except Exception as e:
                warnings.append(f"Не удалось получить память процесса: {e}")

            try:
                bot_mem_percent = f"{proc.memory_percent():.4f}%"
            except Exception as e:
                warnings.append(f"Не удалось получить % памяти процесса: {e}")

            try:
                process_threads = str(proc.num_threads())
            except Exception as e:
                warnings.append(f"Не удалось получить число потоков процесса: {e}")

            try:
                process_files = str(len(proc.open_files()))
            except Exception as e:
                warnings.append(f"Не удалось получить число открытых файлов процесса: {e}")

            try:
                process_start_ts = float(proc.create_time())
                process_start_text = datetime.fromtimestamp(process_start_ts).strftime("%Y-%m-%d %H:%M:%S")
            except Exception:
                pass

        try:
            vm = psutil.virtual_memory()
            ram_used_line = f"{_format_bytes(vm.used)} / {_format_bytes(vm.total)} ({vm.percent:.2f}%)"
            ram_available_line = _format_bytes(vm.available)
        except Exception as e:
            warnings.append(f"Не удалось получить данные RAM: {e}")

        try:
            sm = psutil.swap_memory()
            swap_line = f"{_format_bytes(sm.used)} / {_format_bytes(sm.total)} ({sm.percent:.2f}%)"
        except Exception as e:
            warnings.append(f"Не удалось получить данные swap: {e}")

        try:
            net = psutil.net_io_counters()
            net_sent = _format_bytes(net.bytes_sent)
            net_recv = _format_bytes(net.bytes_recv)
            net_packets = f"{net.packets_sent} / {net.packets_recv}"
        except Exception as e:
            warnings.append(f"Не удалось получить сетевые счётчики: {e}")
    else:
        warnings.append("Модуль psutil не установлен, часть метрик недоступна.")

        fallback_mem = _try_get_system_memory_without_psutil()
        if fallback_mem is not None:
            total, used, available, percent = fallback_mem
            ram_used_line = f"{_format_bytes(used)} / {_format_bytes(total)} ({percent:.2f}%)"
            ram_available_line = _format_bytes(available)
        else:
            warnings.append("Не удалось получить RAM fallback-методом.")
    if process_threads == "н/д":
        process_threads = str(threading.active_count())

    disk_total = None
    disk_used = None
    disk_free = None
    disk_percent = "н/д"
    try:
        usage = shutil.disk_usage(paths.ROOT_DIR)
        disk_total = int(usage.total)
        disk_used = int(usage.used)
        disk_free = int(usage.free)
        disk_percent = _safe_percent(disk_used, disk_total)
    except Exception as e:
        warnings.append(f"Не удалось получить использование диска: {e}")

    bot_dirs = [
        ("bot_settings", paths.BOT_SETTINGS_DIR),
        ("bot_data", paths.BOT_DATA_DIR),
        ("logs", paths.LOGS_DIR),
        ("storage", paths.STORAGE_DIR),
    ]
    bot_dir_sizes: list[tuple[str, str]] = []
    bot_total_size = 0
    for label, path in bot_dirs:
        try:
            size = _get_dir_size(path)
            bot_total_size += size
            bot_dir_sizes.append((label, _format_bytes(size)))
        except Exception as e:
            bot_dir_sizes.append((label, "н/д"))
            warnings.append(f"Не удалось посчитать размер директории {label}: {e}")

    playerok_status = "н/д"
    try:
        from plbot.playerokbot import get_playerok_bot
        plbot = get_playerok_bot()
        if plbot is None:
            playerok_status = "⚪️ Не инициализирован"
        elif getattr(plbot, "is_connected", False):
            playerok_status = "🟢 Подключен"
        else:
            playerok_status = "🔴 Не подключен"
    except Exception as e:
        warnings.append(f"Не удалось получить статус Playerok в памяти: {e}")

    warning_block = ""
    if warnings:
        unique_warnings = []
        for item in warnings:
            text = str(item).strip()
            if not text:
                continue
            if text not in unique_warnings:
                unique_warnings.append(text)

        warning_lines = []
        for warn in unique_warnings[:8]:
            escaped = html.escape(warn)
            if len(escaped) > 120:
                escaped = escaped[:117] + "..."
            warning_lines.append(f"• {escaped}")

        warning_block = (
            "\n⚠️ <b>Ограничения диагностики</b>\n"
            + "\n".join(warning_lines)
        )
    else:
        warning_block = "\n✅ <i>Все ключевые метрики успешно собраны.</i>"

    report_lines: list[str] = [
        "🧪 <b>Подробная диагностика системы</b>",
        f"🕒 <b>Время:</b> <code>{html.escape(now_text)}</code>",
        "",
        "🖥️ <b>Общая информация</b>",
        f"• Хост: <code>{html.escape(hostname)}</code>",
        f"• Локальный IP: <code>{html.escape(local_ip)}</code>",
        f"• ОС: <code>{html.escape(os_text)}</code>",
        f"• PID процесса: <code>{process_id}</code>",
        f"• Platform: <code>{html.escape(sys.platform)}</code>",
    ]

    memory_lines: list[str] = []
    if ram_used_line != "н/д":
        memory_lines.append(f"• RAM (система): <b>{html.escape(ram_used_line)}</b>")
    if ram_available_line != "н/д":
        memory_lines.append(f"• RAM доступно: <b>{html.escape(ram_available_line)}</b>")
    if bot_mem_percent != "н/д":
        memory_lines.append(f"• Доля RAM бота: <b>{html.escape(bot_mem_percent)}</b>")

    if memory_lines:
        report_lines.extend(["", "🧠 <b>Память</b>", *memory_lines])

    report_lines.extend([
        "",
        "💾 <b>Диск и хранилище</b>",
        f"• Диск проекта: <b>{_format_bytes(disk_used)}</b> / <b>{_format_bytes(disk_total)}</b> ({disk_percent})",
        f"• Свободно на диске: <b>{_format_bytes(disk_free)}</b>",
        f"• Размер данных бота: <b>{_format_bytes(bot_total_size)}</b>",
    ])
    report_lines.extend([f"• {html.escape(name)}: <b>{html.escape(size)}</b>" for name, size in bot_dir_sizes])

    network_lines: list[str] = []
    if net_sent != "н/д":
        network_lines.append(f"• Отправлено (система): <b>{html.escape(net_sent)}</b>")
    if net_recv != "н/д":
        network_lines.append(f"• Получено (система): <b>{html.escape(net_recv)}</b>")
    if network_lines:
        report_lines.extend(["", "🌐 <b>Сеть</b>", *network_lines])

    process_lines = [
        f"• Старт процесса: <code>{html.escape(process_start_text)}</code>",
        f"• Потоки процесса: <b>{html.escape(process_threads)}</b>",
        f"• Открытые файлы: <b>{html.escape(process_files)}</b>",
        f"• Playerok (в памяти): <b>{playerok_status}</b>",
        f"• Диагностический backend: <b>{'psutil' if psutil is not None else 'fallback'}</b>",
    ]
    report_lines.extend(["", "🤖 <b>Процесс бота</b>", *process_lines, warning_block])

    report = "\n".join(report_lines)

    return report


@router.message(Command("start"))
async def handler_start(message: types.Message, state: FSMContext):
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    start_banner_path = await _ensure_start_banner_image_path()
    try:
        if start_banner_path:
            signature, cached_file_id = _get_cached_start_banner_file_id(start_banner_path)
            sent_photo_message = None

            if cached_file_id:
                try:
                    sent_photo_message = await message.answer_photo(
                        photo=cached_file_id,
                        caption=templ.start_banner_caption_text(),
                        parse_mode="HTML",
                        reply_markup=templ.start_shortcuts_kb(),
                    )
                except Exception as e:
                    logger.debug("Кэшированный file_id стартового баннера не сработал, перезагружаю файл: %s", e)

            if sent_photo_message is None:
                sent_photo_message = await message.answer_photo(
                    photo=FSInputFile(start_banner_path),
                    caption=templ.start_banner_caption_text(),
                    parse_mode="HTML",
                    reply_markup=templ.start_shortcuts_kb(),
                )
                photo_sizes = getattr(sent_photo_message, "photo", None) or []
                if photo_sizes:
                    uploaded_file_id = getattr(photo_sizes[-1], "file_id", None)
                    if isinstance(uploaded_file_id, str) and uploaded_file_id:
                        _cache_start_banner_file_id(signature, uploaded_file_id)
        else:
            await message.answer(
                text=templ.start_banner_caption_text(),
                parse_mode="HTML",
                reply_markup=templ.start_shortcuts_kb(),
            )
    except Exception as e:
        logger.warning("Не удалось отправить стартовый баннер: %s", e)

@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_MAIN_MENU)
async def handler_start_shortcut_main_menu(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    await throw_float_message(
        state=state,
        message=message,
        text=templ.menu_text(),
        reply_markup=templ.menu_kb(page=0),
        send=True,
    )


@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_DEALS)
async def handler_start_shortcut_deals(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.deals import show_deals_menu

    await show_deals_menu(message=message, state=state, force_reload=True)


@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_ITEMS)
async def handler_start_shortcut_items(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.items import show_items_menu

    await show_items_menu(message=message, state=state, force_reload=True)


@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_CHATS)
async def handler_start_shortcut_chats(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.chats import show_chats_menu

    await show_chats_menu(message=message, state=state, force_reload=True)


@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_REVIEWS)
async def handler_start_shortcut_reviews(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.reviews import show_reviews

    await show_reviews(message=message, state=state, reset_filter=True)


@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_WALLET)
async def handler_start_shortcut_wallet(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.withdraw import show_wallet

    await show_wallet(message=message, state=state, send=True)


@router.message(StateFilter(None), F.text == templ.START_SHORTCUT_PROFILE)
async def handler_start_shortcut_profile(message: types.Message, state: FSMContext):
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)
    await throw_float_message(
        state=state,
        message=message,
        text=templ.profile_text(),
        reply_markup=templ.profile_kb(),
        send=True,
    )


@router.message(Command("developer"))
async def handler_developer(message: types.Message, state: FSMContext):
    """
    Обработчик команды /developer
    Открывает настройки разработчика
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)
    await throw_float_message(
        state=state,
        message=message,
        text=templ.settings_developer_text(),
        reply_markup=templ.settings_developer_kb()
    )


@router.message(Command("watermark"))
async def handler_watermark(message: types.Message, state: FSMContext):
    """
    Обработчик команды /watermark
    Открывает настройки водяного знака
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)
    await throw_float_message(
        state=state,
        message=message,
        text=templ.settings_watermark_text(),
        reply_markup=templ.settings_watermark_kb()
    )


@router.message(Command("profile"))
async def handler_profile(message: types.Message, state: FSMContext):
    """
    Обработчик команды /profile
    Открывает профиль пользователя Playerok
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)
    await throw_float_message(
        state=state,
        message=message,
        text=templ.profile_text(),
        reply_markup=templ.profile_kb()
    )


@router.message(Command("deals"))
async def handler_deals(message: types.Message, state: FSMContext):
    """
    Обработчик команды /deals
    Открывает меню поиска и фильтрации сделок.
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.deals import show_deals_menu

    await show_deals_menu(message, state, reset=True, force_reload=True)


@router.message(Command("items"))
async def handler_items(message: types.Message, state: FSMContext):
    """
    Обработчик команды /items
    Открывает меню просмотра и фильтрации товаров аккаунта.
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.items import show_items_menu

    await show_items_menu(message, state, reset=True, force_reload=True)


@router.message(Command("chats"))
async def handler_chats(message: types.Message, state: FSMContext):
    """
    Обработчик команды /chats
    Открывает меню просмотра чатов аккаунта.
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"]["signed_users"]:
        return await do_auth(message, state)

    from ..callback_handlers.chats import show_chats_menu

    await show_chats_menu(message, state, reset=True, force_reload=True)


@router.message(Command("restart"))
async def handler_restart(message: types.Message, state: FSMContext):
    """
    Обработчик команды /restart
    Перезагружает бота (доступно только администраторам)
    """
    config = sett.get("config")
    
    # Проверяем, является ли пользователь администратором
    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await message.answer("❌ У вас нет прав для выполнения этой команды.")
    
    try:
        # Отправляем сообщение о начале перезагрузки
        await message.answer(
            "🔄 <b>Перезагрузка бота...</b>",
            parse_mode="HTML"
        )
        await asyncio.sleep(0.5)
        app_restart()
        
    except Exception as e:
        await message.answer(f"❌ Произошла ошибка при перезагрузке: {str(e)}")


@router.message(Command("update"))
async def handler_update(message: types.Message, state: FSMContext):
    """
    Обработчик команды /update
    Проверяет наличие новой версии и обновляет бота вручную.
    """
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await do_auth(message, state)

    await state.set_state(None)
    status_message = await throw_float_message(
        state=state,
        message=message,
        text=templ.do_action_text("🔎 Проверяю наличие обновлений..."),
        delete_user_message=False,
    )

    async def update_status_text(text: str):
        nonlocal status_message
        status_message = await throw_float_message(
            state=state,
            message=status_message or message,
            text=templ.do_action_text(text),
            delete_user_message=False,
        )

    loop = asyncio.get_running_loop()
    update_status = await loop.run_in_executor(None, get_update_status)
    status = update_status.get("status")
    current_version = update_status.get("current_version") or "unknown"
    latest_version = update_status.get("latest_version") or "unknown"

    if status == "error":
        error_message = html.escape(str(update_status.get("error") or "Неизвестная ошибка"))
        await update_status_text(
            f"❌ Не удалось проверить обновления: <code>{error_message}</code>"
        )
        return

    if status == "no_releases":
        await update_status_text("ℹ️ В репозитории пока нет релизов.")
        return

    if status == "version_not_found":
        await update_status_text(
            f"ℹ️ Текущая версия <code>{current_version}</code> не найдена среди релизов.\n"
            f"Последняя версия: <code>{latest_version}</code>"
        )
        return

    if status == "up_to_date":
        await update_status_text(
            f"✅ У вас уже установлена последняя версия: <code>{current_version}</code>"
        )
        return

    if status != "update_available":
        await update_status_text("ℹ️ Обновление не требуется.")
        return

    if SKIP_UPDATES:
        await update_status_text(
            "⏭ Установка обновления пропущена, потому что "
            "<code>SKIP_UPDATES=True</code> в <code>__init__.py</code>."
        )
        return

    exported_backup = None
    try:
        await update_status_text("📦 Формирую backup перед обновлением...")

        # Если .json > 20 МБ — дополнительно пакуется в .zip и отправляются оба файла (.zip + .json)
        exported_backup = await loop.run_in_executor(
            None,
            export_backup_files,
            "seal_config_backup",
        )
        backup_summary = format_backup_summary(exported_backup.primary_payload)
        if exported_backup.primary_is_zip:
            backup_summary += "\n🗜 Формат: <b>ZIP-архив</b> (для загрузки обратно в бота используйте именно этот файл)."
        if os.path.getsize(exported_backup.primary_path) > TELEGRAM_BOT_DOWNLOAD_LIMIT:
            backup_summary += (
                "\n⚠️ Файл больше 20 МБ даже без картинок — загрузить его обратно через бота "
                "не получится (ограничение Telegram)."
            )

        await message.answer(
            text=templ.config_backup_warning_block(),
            parse_mode="HTML",
        )
        await message.answer_document(
            document=FSInputFile(
                exported_backup.primary_path,
                filename=os.path.basename(exported_backup.primary_path),
            ),
            caption=templ.config_backup_export_caption(backup_summary),
            parse_mode="HTML",
        )
        if exported_backup.extra_json_path and os.path.exists(exported_backup.extra_json_path):
            try:
                await message.answer_document(
                    document=FSInputFile(
                        exported_backup.extra_json_path,
                        filename=os.path.basename(exported_backup.extra_json_path),
                    ),
                    caption=templ.config_backup_extra_json_caption(),
                    parse_mode="HTML",
                )
            except Exception as extra_err:
                logger.warning("Не удалось отправить дополнительный JSON backup перед обновлением: %s", extra_err)
    except Exception as e:
        logger.exception("Ошибка при подготовке/отправке backup перед обновлением: %s", e)
        await update_status_text(
            f"❌ Не удалось отправить backup перед обновлением: "
            f"<code>{html.escape(str(e))}</code>\n"
            "Продолжаю установку обновления без backup."
        )
    finally:
        if exported_backup is not None:
            exported_backup.cleanup()

    try:
        await update_status_text(
            f"⬇️ Устанавливаю обновление до версии <code>{latest_version}</code>..."
        )

        install_status = await loop.run_in_executor(
            None,
            install_release_update,
            update_status["latest_release"],
            False,
        )
        install_result = install_status.get("status")

        if install_result == "updated":
            await update_status_text(
                f"✅ Обновление <code>{latest_version}</code> установлено. Перезапускаю бота..."
            )

            release_info = update_status.get("latest_release") or {}
            release_body = str(release_info.get("body") or "").strip()
            if release_body:
                release_chunks = _split_long_text(release_body)
                total_chunks = len(release_chunks)
                for index, chunk in enumerate(release_chunks, start=1):
                    suffix = f" ({index}/{total_chunks})" if total_chunks > 1 else ""
                    await message.answer(
                        f"📝 Описание релиза {latest_version}{suffix}:\n\n{chunk}"
                    )
            else:
                await message.answer(
                    f"📝 Описание релиза {latest_version} отсутствует на GitHub."
                )

            await asyncio.sleep(0.5)
            app_restart()
            return

        if install_result == "download_failed":
            fail_text = "❌ Не удалось скачать файлы обновления."
        elif install_result == "install_failed":
            fail_text = "❌ Обновление скачано, но установить его не удалось."
        else:
            fail_text = (
                "❌ Не удалось установить обновление: "
                f"<code>{html.escape(str(install_status.get('error') or 'Неизвестная ошибка'))}</code>"
            )

        await update_status_text(fail_text)
    except Exception as e:
        logger.exception("Ошибка при ручном обновлении: %s", e)
        await update_status_text(
            f"❌ Ошибка при установке обновления: <code>{html.escape(str(e))}</code>"
        )


@router.message(Command("config_backup"))
async def handler_config_backup(message: types.Message, state: FSMContext):
    """
    Обработчик команды /config_backup
    Показывает меню управления backup-конфигом
    """
    await state.set_state(None)
    config = sett.get("config")
    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await do_auth(message, state)

    await throw_float_message(
        state=state,
        message=message,
        text=templ.config_backup_text(),
        reply_markup=templ.config_backup_kb()
    )


@router.message(Command("power_off", "poweroff"))
async def handler_power_off(message: types.Message, state: FSMContext):
    """
    Обработчик команды /power_off
    Полностью выключает бота (доступно только администраторам)
    """
    config = sett.get("config")
    
    # Проверяем, является ли пользователь администратором
    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await message.answer("❌ У вас нет прав для выполнения этой команды.")
    
    try:
        # Отправляем сообщение о выключении
        await message.answer("⚡️ Выключаю бота... До свидания!")
        
        # Даем время на отправку сообщения
        await asyncio.sleep(0.5)

        # os._exit не вызывает atexit — сохраняем отложенные данные статистики по товарам
        try:
            from plbot import product_stats
            product_stats.flush()
        except Exception:
            pass

        # Завершаем процесс
        os._exit(0)
        
    except Exception as e:
        await message.answer(f"❌ Произошла ошибка при выключении: {str(e)}")


@router.message(Command("fingerprint"))
async def handler_fingerprint(message: types.Message, state: FSMContext, bot: Bot):
    """
    Обработчик команды /fingerprint
    Генерирует fingerprint для привязки лицензии к боту
    
    ВАЖНО: Fingerprint использует ТОЛЬКО Bot ID!
    FINGERPRINT = SHA256(BOT_ID)[:32]
    
    Это гарантирует что плагин работает только с конкретным ботом.
    """
    config = sett.get("config")
    
    # Проверяем авторизацию
    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await do_auth(message, state)
    
    try:
        import hashlib
        
        # ═══════════════════════════════════════════════════════════════
        # 1. ПОЛУЧАЕМ BOT ID
        # ═══════════════════════════════════════════════════════════════
        bot_info = await bot.get_me()
        bot_id = bot_info.id
        
        # ═══════════════════════════════════════════════════════════════
        # 2. ГЕНЕРИРУЕМ FINGERPRINT (ТОЛЬКО Bot ID)
        # ═══════════════════════════════════════════════════════════════
        fingerprint_raw = str(bot_id)
        fingerprint_full = hashlib.sha256(fingerprint_raw.encode()).hexdigest()
        
        # Берём первые 32 символа для отображения
        fingerprint = fingerprint_full[:32].upper()
        formatted = "-".join([fingerprint[i:i+4] for i in range(0, 32, 4)])
        
        await message.answer(
            f"🦭 <b>Твой Fingerprint V3</b>\n\n"
            f"<code>{formatted}</code>\n\n"
            f"📋 <i>Скопируй и отправь при покупке плагина.</i>\n"
            f"🔒 <i>Плагин будет привязан ТОЛЬКО к этому боту!</i>\n\n",

            parse_mode="HTML"
        )
        
    except Exception as e:
        await message.answer(f"❌ Ошибка при генерации fingerprint: {str(e)}")


@router.message(Command("sys"))
async def handler_sys(message: types.Message, state: FSMContext):
    """
    Обработчик команды /sys
    Показывает подробную диагностику системы и процесса бота.
    """
    config = sett.get("config")

    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await do_auth(message, state)

    await state.set_state(None)
    checking_msg = await message.answer(
        "🧪 <b>Собираю подробную диагностику системы...</b>",
        parse_mode="HTML",
    )

    try:
        loop = asyncio.get_running_loop()
        report_text = await loop.run_in_executor(None, _build_sys_report)
        await checking_msg.edit_text(report_text, parse_mode="HTML")
    except Exception as e:
        logger.exception("Ошибка при выполнении команды /sys: %s", e)
        err = html.escape(str(e))
        await checking_msg.edit_text(
            "❌ <b>Не удалось собрать системную диагностику</b>\n\n"
            f"<code>{err[:250]}</code>\n\n"
            "<i>Проверьте доступность системных методов и повторите команду.</i>",
            parse_mode="HTML",
        )


@router.message(Command("playerok_status"))
async def handler_playerok_status(message: types.Message, state: FSMContext):
    """
    Обработчик команды /playerok_status
    Показывает статус подключения к Playerok
    """
    config = sett.get("config")
    
    # Проверяем авторизацию
    if message.from_user.id not in config["telegram"]["bot"].get("signed_users", []):
        return await do_auth(message, state)
    
    # Отправляем промежуточное сообщение
    checking_msg = await message.answer("🔄 <b>Проверяю подключение к Playerok...</b>", parse_mode="HTML")
    
    try:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from .. import callback_datas as calls

        probe_account = None
        last_error = None
        loop = asyncio.get_running_loop()

        # Делаем 2 реальных запроса к Playerok.
        for attempt in range(1, 3):
            try:
                probe_account = await loop.run_in_executor(None, _probe_playerok_account, config)
                last_error = None
                break
            except Exception as e:
                last_error = e
                if attempt == 1:
                    await checking_msg.edit_text(
                        "❌ <b>Не удаётся подключиться, пробую ещё...</b>",
                        parse_mode="HTML",
                    )
                    await asyncio.sleep(0.4)

        stability_block = _format_playerok_stability_block()

        if probe_account:
            # Подключено
            try:
                username = probe_account.profile.username
                user_id = probe_account.profile.id
            except Exception:
                username = "Неизвестно"
                user_id = "Неизвестно"

            proxy_status = "🟢 Активен" if config["playerok"]["api"]["proxy"] else "⚫ Не используется"

            text = (
                f"🟢 <b>Playerok подключен</b>\n\n"
                f"<b>Аккаунт:</b> @{username}\n"
                f"<b>ID:</b> <code>{user_id}</code>\n"
                f"<b>Прокси:</b> {proxy_status}\n\n"
                f"<i>✅ Бот работает нормально</i>"
                f"{stability_block}"
            )

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить статус", callback_data="refresh_playerok_status")]
            ])

            await checking_msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
        else:
            # После второй неудачи показываем ошибку.
            error_msg = html.escape(str(last_error) if last_error else "Неизвестная ошибка")
            text = (
                f"🔴 <b>Playerok не подключен</b>\n\n"
                f"<b>Ошибка:</b>\n<code>{error_msg[:200]}</code>\n\n"
                f"<i>⚠️ Проверьте настройки токена и прокси</i>"
                f"{stability_block}"
            )

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Переподключить", callback_data="reconnect_playerok")],
                [InlineKeyboardButton(text="⚙️ Настройки аккаунта", callback_data=calls.SettingsNavigation(to="account").pack())]
            ])

            await checking_msg.edit_text(text, parse_mode="HTML", reply_markup=kb)
            
    except Exception as e:
        error_text = html.escape(str(e))
        stability_block = _format_playerok_stability_block()
        await checking_msg.edit_text(
            f"❌ <b>Ошибка при проверке статуса</b>\n\n"
            f"<code>{error_text[:200]}</code>"
            f"{stability_block}",
            parse_mode="HTML"
        )



@router.callback_query(F.data == "refresh_playerok_status")
async def callback_refresh_playerok_status(callback: types.CallbackQuery):
    """Обновляет статус подключения к Playerok."""
    await callback.message.edit_text("🔄 <b>Проверяю подключение к Playerok...</b>", parse_mode="HTML")
    await callback.answer()

    try:
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from .. import callback_datas as calls

        config = sett.get("config")

        probe_account = None
        last_error = None
        loop = asyncio.get_running_loop()

        # Делаем 2 реальных запроса к Playerok.
        for attempt in range(1, 3):
            try:
                probe_account = await loop.run_in_executor(None, _probe_playerok_account, config)
                last_error = None
                break
            except Exception as e:
                last_error = e
                if attempt == 1:
                    await callback.message.edit_text(
                        "❌ <b>Не удаётся подключиться, пробую ещё...</b>",
                        parse_mode="HTML",
                    )
                    await asyncio.sleep(0.4)

        stability_block = _format_playerok_stability_block()

        if probe_account:
            try:
                username = probe_account.profile.username
                user_id = probe_account.profile.id
            except Exception:
                username = "Неизвестно"
                user_id = "Неизвестно"

            proxy_status = "🟢 Активен" if config["playerok"]["api"]["proxy"] else "⚫ Не используется"

            text = (
                f"🟢 <b>Playerok подключен</b>\n\n"
                f"<b>Аккаунт:</b> @{username}\n"
                f"<b>ID:</b> <code>{user_id}</code>\n"
                f"<b>Прокси:</b> {proxy_status}\n\n"
                f"<i>✅ Бот работает нормально</i>"
                f"{stability_block}"
            )

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить статус", callback_data="refresh_playerok_status")]
            ])

            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        else:
            error_msg = html.escape(str(last_error) if last_error else "Неизвестная ошибка")
            text = (
                f"🔴 <b>Playerok не подключен</b>\n\n"
                f"<b>Ошибка:</b>\n<code>{error_msg[:200]}</code>\n\n"
                f"<i>⚠️ Проверьте настройки токена и прокси</i>"
                f"{stability_block}"
            )

            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Переподключить", callback_data="reconnect_playerok")],
                [InlineKeyboardButton(text="⚙️ Настройки аккаунта", callback_data=calls.SettingsNavigation(to="account").pack())]
            ])

            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)

    except Exception as e:
        error_text = html.escape(str(e))
        stability_block = _format_playerok_stability_block()
        await callback.message.edit_text(
            f"❌ <b>Ошибка при проверке</b>\n\n<code>{error_text[:200]}</code>{stability_block}",
            parse_mode="HTML"
        )


@router.callback_query(F.data == "reconnect_playerok")
async def callback_reconnect_playerok(callback: types.CallbackQuery):
    """Переподключает к Playerok."""
    # Показываем промежуточное сообщение
    await callback.message.edit_text("🔄 <b>Переподключаюсь к Playerok...</b>", parse_mode="HTML")
    await callback.answer()
    
    try:
        from plbot.playerokbot import PlayerokBot
        from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
        from .. import callback_datas as calls
        
        playerok_bot = PlayerokBot()
        success, reconnect_msg = playerok_bot.reconnect()
        
        config = sett.get("config")
        
        if success and playerok_bot.is_connected:
            # Успешно переподключено
            try:
                username = playerok_bot.playerok_account.profile.username
                user_id = playerok_bot.playerok_account.profile.id
            except:
                username = "Неизвестно"
                user_id = "Неизвестно"
            
            proxy_status = "🟢 Активен" if config["playerok"]["api"]["proxy"] else "⚫ Не используется"
            
            text = (
                f"🟢 <b>Playerok подключен</b>\n\n"
                f"<b>Аккаунт:</b> @{username}\n"
                f"<b>ID:</b> <code>{user_id}</code>\n"
                f"<b>Прокси:</b> {proxy_status}\n\n"
                f"<i>✅ Переподключение успешно!</i>"
            )
            
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Обновить статус", callback_data="refresh_playerok_status")]
            ])
            
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
        else:
            # Не удалось переподключиться
            error_msg = str(reconnect_msg or playerok_bot.connection_error or "Неизвестная ошибка")
            error_msg = error_msg.replace("<", "&lt;").replace(">", "&gt;").replace("&", "&amp;")
            
            text = (
                f"🔴 <b>Не удалось переподключиться</b>\n\n"
                f"<b>Ошибка:</b>\n<code>{error_msg[:200]}</code>\n\n"
                f"<i>⚠️ Проверьте настройки токена и прокси</i>"
            )
            
            kb = InlineKeyboardMarkup(inline_keyboard=[
                [InlineKeyboardButton(text="🔄 Попробовать снова", callback_data="reconnect_playerok")],
                [InlineKeyboardButton(text="⚙️ Настройки аккаунта", callback_data=calls.SettingsNavigation(to="account").pack())]
            ])
            
            await callback.message.edit_text(text, parse_mode="HTML", reply_markup=kb)
            
    except Exception as e:
        error_text = str(e).replace("<", "&lt;").replace(">", "&gt;").replace("&", "&amp;")
        await callback.message.edit_text(
            f"❌ <b>Ошибка переподключения</b>\n\n<code>{error_text[:200]}</code>",
            parse_mode="HTML"
        )

