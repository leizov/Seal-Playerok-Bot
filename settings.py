import os
import json
import copy
import shutil
import stat
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from logging import getLogger

# Импорт путей из центрального модуля
import paths

logger = getLogger("settings")


@dataclass
class SettingsFile:
    name: str
    path: str
    need_restore: bool
    default: list | dict

CONFIG = SettingsFile(
    name="config",
    path=paths.CONFIG_FILE,
    need_restore=True,
    default={
        "activation_code": "",  # Код активации из бота @SealPlayerokBot
        "playerok": {
            "api": {
                "api_key": "",
                "token": "",
                "cookies": "",
                "user_id": "",
                "username": "",
                "user_agent": "",
                "proxy": "",
                "requests_timeout": 10,
                "listener_requests_delay": 4
            },
            "watermark": {
                "enabled": True,
                "value": "🦭 𝗦𝗲𝗮𝗹 𝗣𝗹𝗮𝘆𝗲𝗿𝗼𝗸 𝗕𝗼𝘁 🦭"
            },
            "read_chat": {
                "enabled": True
            },
            "first_message": {
                "enabled": False
            },
            "custom_commands": {
                "enabled": True
            },
            "auto_deliveries": {
                "enabled": True
            },
            "auto_restore_items": {
                "enabled": False,
                "expired": False,
                "all": True
            },
            "auto_raise_items": {
                "enabled": False,
                "mode": "interval",
                "interval_hours": 24.0,
                "timings": [],
                "all": True,
                "source": "lots"
            },
            "auto_complete_deals": {
                "enabled": False,
                "all": True
            },
            "auto_reminder": {
                "enabled": False,
                "interval_hours": 24.0,
                "max_reminders": 3,
                "message_text": "⏰ Пожалуйста, подтвердите сделку, вы уже получили свой товар!\n🔗 {deal_link}"
            },
            "review_monitoring": {
                "enabled": True,
                "wait_minutes": 10,
                "check_interval": 30
            },
            "tg_logging": {
                "enabled": True,
                "chat_id": "",
                "events": {
                    "new_user_message": True,
                    "new_system_message": True,
                    "new_deal": True,
                    "new_review": True,
                    "new_problem": True,
                    "deal_status_changed": True,
                    "item_raised": True,
                }
            },
        },
        "telegram": {
            "api": {
                "token": "",
                # Основной способ подключения к Telegram: direct | worker | proxy
                # (пусто — выбрать автоматически по заполненным полям).
                "mode": "",
                "proxy": "",
                # Адрес собственного Cloudflare Worker вместо api.telegram.org
                "custom_api_url": "",
                # Пробовать запасные способы, если основной перестал работать
                "auto_fallback": True
            },
            "bot": {
                "password": "",
                "password_auth_enabled": True,
                "signed_users": []
            }
        }
    }
)
MESSAGES = SettingsFile(
    name="messages",
    path=paths.MESSAGES_FILE,
    need_restore=True,
    default={
        "first_message": {
            "enabled": False,
            "cooldown_days": 7,  # Количество дней до повторной отправки приветствия
            "text": [
                "🦭 Привет, {username}!",
            ]
        },
        "cmd_error": {
            "enabled": True,
            "text": [
                "❌ При вводе команды произошла ошибка: {error}"
            ]
        },
        "cmd_commands": {
            "enabled": True,
            "text": [
                "🕹️ Основные команды:",
                "・ !продавец — уведомить и позвать продавца в этот чат"
            ]
        },
        "cmd_seller": {
            "enabled": True,
            "text": [
                "💬 Продавец был вызван в этот чат. Ожидайте, пока он подключиться к диалогу..."
            ]
        },
        "new_deal": {
            "enabled": False,
            "text": [
                "📋 Спасибо за покупку «{deal_item_name}» в количестве {deal_amount} шт.",
                ""
                "Продавца сейчас может не быть на месте, чтобы позвать его, используйте команду !продавец."
            ]
        },
        "deal_pending": {
            "enabled": False,
            "text": [
                "⌛ Отправьте нужные данные, чтобы я смог выполнить ваш заказ"
            ]
        },
        "deal_sent": {
            "enabled": False,
            "text": [
                "✅ Я подтвердил выполнение вашего заказа! Если вы не получили купленный товар - напишите это в чате"
            ]
        },
        "deal_confirmed": {
            "enabled": False,
            "text": [
                "🌟 Спасибо за успешную сделку. Буду рад, если оставите отзыв. Жду вас в своём магазине в следующий раз, удачи!"
            ]
        },
        "deal_refunded": {
            "enabled": False,
            "text": [
                "📦 Заказ был возвращён. Надеюсь эта сделка не принесла вам неудобств. Жду вас в своём магазине в следующий раз, удачи!"
            ]
        },
        "deal_has_problem": {
            "enabled": False,
            "text": [
                "Пожалуйста, опишите детали своей претензии в чате, чтобы мы быстрее её решили."
            ]
        },
        "deal_problem_resolved": {
            "enabled": False,
            "text": [
                "Если остались вопросы, напишите в чат."
            ]
        },
        "new_review_response": {
            "enabled": False,
            "text": [
                "⭐ Большое спасибо за отзыв! Ваше мнение очень важно для нас."
            ]
        }
    }
)
CUSTOM_COMMANDS = SettingsFile(
    name="custom_commands",
    path=paths.CUSTOM_COMMANDS_FILE,
    need_restore=False,
    default={}
)
AUTO_DELIVERIES = SettingsFile(
    name="auto_deliveries",
    path=paths.AUTO_DELIVERIES_FILE,
    need_restore=False,
    default=[]
)
AUTO_RESTORE_ITEMS = SettingsFile(
    name="auto_restore_items",
    path=paths.AUTO_RESTORE_ITEMS_FILE,
    need_restore=False,
    default={
        "included": [],
        "excluded": []
    }
)
AUTO_RAISE_ITEMS = SettingsFile(
    name="auto_raise_items",
    path=paths.AUTO_RAISE_ITEMS_FILE,
    need_restore=False,
    default={
        "included": [],
        "excluded": []
    }
)
AUTO_RAISE_PACKS = SettingsFile(
    name="auto_raise_packs",
    path=paths.AUTO_RAISE_PACKS_FILE,
    need_restore=False,
    default=[]
)
AUTO_COMPLETE_ITEMS = SettingsFile(
    name="auto_complete_items",
    path=paths.AUTO_COMPLETE_ITEMS_FILE,
    need_restore=False,
    default={
        "included": [],
        "excluded": []
    }
)
QUICK_REPLIES = SettingsFile(
    name="quick_replies",
    path=paths.QUICK_REPLIES_FILE,
    need_restore=False,
    default={
        "Ожидание": "Отвечу чуть позже, пожалуйста подождите.",
        "Спасибо": "Спасибо за покупку! Буду рад видеть вас снова!"
    }
)
PROXY_LIST = SettingsFile(
    name="proxy_list",
    path=paths.PROXY_LIST_FILE,
    need_restore=False,
    default={}  # {id: proxy_string}
)
DATA = [
    CONFIG,
    MESSAGES,
    CUSTOM_COMMANDS,
    AUTO_DELIVERIES,
    AUTO_RESTORE_ITEMS,
    AUTO_RAISE_ITEMS,
    AUTO_RAISE_PACKS,
    AUTO_COMPLETE_ITEMS,
    QUICK_REPLIES,
    PROXY_LIST,
]


def validate_config(config, default):
    """
    Проверяет структуру конфига на соответствие стандартному шаблону.

    :param config: Текущий конфиг.
    :type config: `dict`

    :param default: Стандартный шаблон конфига.
    :type default: `dict`

    :return: True если структура валидна, иначе False.
    :rtype: bool
    """
    for key, value in default.items():
        if key not in config:
            return False
        if type(config[key]) is not type(value):
            return False
        if isinstance(value, dict) and isinstance(config[key], dict):
            if not validate_config(config[key], value):
                return False
    return True


def restore_config(config: dict, default: dict):
    """
    Восстанавливает недостающие параметры в конфиге из стандартного шаблона.
    И удаляет параметры из конфига, которых нету в стандартном шаблоне.

    :param config: Текущий конфиг.
    :type config: `dict`

    :param default: Стандартный шаблон конфига.
    :type default: `dict`

    :return: Восстановленный конфиг.
    :rtype: `dict`
    """
    config = copy.deepcopy(config)

    def check_default(config, default):
        for key, value in dict(default).items():
            if key not in config:
                config[key] = value
            elif type(value) is not type(config[key]):
                try:
                    equal = value == config[key]
                    if equal:
                        pass
                except:
                    config[key] = value
            elif isinstance(value, dict) and isinstance(config[key], dict):
                check_default(config[key], value)
        return config

    config = check_default(config, default)
    return config


# Один процесс пишет и читает настройки из разных потоков (Telegram, рефрешер, слушатель).
_io_lock = threading.RLock()
_path_locks_guard = threading.Lock()
_path_locks: dict[str, threading.RLock] = {}
_cache: dict[str, tuple[tuple[int, int, int], list | dict]] = {}
_READ_ATTEMPTS = 5
_READ_RETRY_DELAY = 0.2
_REPLACE_ATTEMPTS = 10
_REPLACE_RETRY_DELAY = 0.1


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.abspath(path))


def _lock_for(path: str) -> threading.RLock:
    key = _norm_path(path)
    with _path_locks_guard:
        lock = _path_locks.get(key)
        if lock is None:
            lock = threading.RLock()
            _path_locks[key] = lock
        return lock


def _file_sig(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
        return (st.st_mtime_ns, st.st_size, st.st_ino)
    except OSError:
        return None


def _cache_put(path: str, data: list | dict) -> None:
    sig = _file_sig(path)
    if sig is not None:
        _cache[_norm_path(path)] = (sig, copy.deepcopy(data))


def _cache_drop(path: str | None = None) -> None:
    if path is None:
        _cache.clear()
    else:
        _cache.pop(_norm_path(path), None)


def _write_json_atomic(path: str, data: list | dict):
    """
    Записывает json через временный файл и os.replace:
    читатель видит либо старый файл целиком, либо новый, но никогда не пустой.
    """
    folder_path = os.path.dirname(path) or "."
    if folder_path and not os.path.exists(folder_path):
        os.makedirs(folder_path, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=f".{os.path.basename(path)}.", suffix=".tmp", dir=folder_path)
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            json.dump(data, f, indent=4, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        # На Windows replace не проходит, пока файл держит другой процесс (редактор, антивирус)
        for attempt in range(_REPLACE_ATTEMPTS):
            try:
                os.replace(tmp_path, path)
                break
            except PermissionError:
                if attempt == _REPLACE_ATTEMPTS - 1:
                    raise
                time.sleep(_REPLACE_RETRY_DELAY)
    except BaseException:
        try:
            os.remove(tmp_path)
        except OSError:
            pass
        raise
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass


def _backup_broken_file(path: str) -> str | None:
    backup_path = f"{path}.{datetime.now():%Y%m%d-%H%M%S}.bak"
    try:
        shutil.copy2(path, backup_path)
        return backup_path
    except OSError:
        return None


def _load_json_locked(path: str, default: list | dict, need_restore: bool = True) -> list | dict:
    """Внутреннее чтение с кэшем в памяти и автоподхватом ручных правок на диске."""
    folder_path = os.path.dirname(path)
    if folder_path and not os.path.exists(folder_path):
        os.makedirs(folder_path, exist_ok=True)

    key = _norm_path(path)
    sig = _file_sig(path)
    if sig is not None:
        cached = _cache.get(key)
        if cached is not None and cached[0] == sig:
            return copy.deepcopy(cached[1])

    if not os.path.exists(path):
        config = copy.deepcopy(default)
        try:
            _write_json_atomic(path, config)
            _cache_put(path, config)
        except Exception as e:
            logger.error(f"[get_json] Не удалось создать {path}: {e}")
        return config

    config = None
    last_error: Exception | None = None
    for _ in range(_READ_ATTEMPTS):
        try:
            with open(path, 'r', encoding='utf-8') as f:
                config = json.load(f)
            last_error = None
            break
        except (OSError, ValueError) as e:
            last_error = e
            time.sleep(_READ_RETRY_DELAY)

    if last_error is not None:
        if isinstance(last_error, ValueError):
            # Файл действительно испорчен: сначала копия, потом шаблон
            backup_path = _backup_broken_file(path)
            logger.error(
                f"[get_json] Файл {path} повреждён ({last_error}). "
                f"Копия: {backup_path or 'не удалось сохранить'}. Восстанавливаю стандартные значения."
            )
            config = copy.deepcopy(default)
            try:
                _write_json_atomic(path, config)
                _cache_put(path, config)
            except Exception as e:
                logger.error(f"[get_json] Не удалось записать стандартные значения в {path}: {e}")
            return config

        # Файл есть, но временно не читается (права, блокировка) — возвращаем кэш, если он есть
        cached = _cache.get(key)
        if cached is not None:
            logger.error(f"[get_json] Не удалось прочитать {path}: {last_error}. Использую данные из кэша.")
            return copy.deepcopy(cached[1])
        logger.error(f"[get_json] Не удалось прочитать {path}: {last_error}. Файл не изменён, использую стандартные значения.")
        return copy.deepcopy(default)

    if need_restore and isinstance(config, dict) and isinstance(default, dict):
        new_config = restore_config(config, default)
        if config != new_config:
            config = new_config
            try:
                _write_json_atomic(path, config)
            except Exception as e:
                logger.error(f"[get_json] Не удалось дописать новые поля в {path}: {e}")

    _cache_put(path, config)
    return copy.deepcopy(config)


def get_json(path: str, default: dict, need_restore: bool = True) -> dict:
    """
    Получает данные файла настроек (с кэшем в памяти и подхватом ручных правок на диске).
    Создаёт файл настроек, если его нет.
    Добавляет новые данные, если такие есть.
    Не перезаписывает файл шаблоном из-за временного сбоя чтения.

    :param path: Путь к json файлу.
    :type path: `str`

    :param default: Стандартный шаблон файла.
    :type default: `dict`

    :param need_restore: Нужно ли сделать проверку на целостность конфига.
    :type need_restore: `bool`
    """
    with _lock_for(path):
        return _load_json_locked(path, default, need_restore)


def set_json(path: str, new: dict):
    """
    Устанавливает новые данные в файл настроек.

    :param path: Путь к json файлу.
    :type path: `str`

    :param new: Новые данные.
    :type new: `dict`
    """
    try:
        logger.debug(f"[set_json] Начало записи в {path}")
        with _lock_for(path):
            _write_json_atomic(path, new)
            _cache_put(path, new)
        logger.debug(f"[set_json] Запись завершена: {path}")
    except PermissionError as e:
        dir_path = os.path.dirname(path)
        logger.error(
            f"[set_json] ОШИБКА ПРАВ ДОСТУПА: {e}\n"
            f"Выполните: sudo chown -R $USER:$USER {dir_path}"
        )
        raise
    except IOError as e:
        logger.error(f"[set_json] ОШИБКА ВВОДА-ВЫВОДА: {e}")
        raise
    except Exception as e:
        logger.error(f"[set_json] НЕОЖИДАННАЯ ОШИБКА: {e}")
        raise


def edit_json(path: str, default: list | dict, mutator, need_restore: bool = True):
    """
    Атомарно (под блокировкой файла) читает актуальные данные, применяет `mutator(data)`
    и сохраняет изменения на диск. Защищает от гонок между потоками и меню Telegram.

    Если `mutator` выбрасывает исключение — файл на диске и кэш не изменяются.
    Возвращает результат `mutator(data)`.
    """
    with _lock_for(path):
        current = _load_json_locked(path, default, need_restore)
        before = copy.deepcopy(current)
        result = mutator(current)
        # Поддерживаем и in-place мутаторы (возвращают None/флаг), и мутаторы, возвращающие новый контейнер
        target = result if isinstance(result, type(default)) else current
        if target != before:
            _write_json_atomic(path, target)
            _cache_put(path, target)
        return copy.deepcopy(result) if isinstance(result, (dict, list)) else result


class Settings:

    @staticmethod
    def _find_file(name: str, data: list[SettingsFile] = DATA) -> SettingsFile:
        for file in data:
            if file.name == name:
                return file
        raise KeyError(f"Файл настроек '{name}' не найден")

    @staticmethod
    def get(name: str, data: list[SettingsFile] = DATA) -> dict | None:
        try:
            file = Settings._find_file(name, data)
            return get_json(file.path, file.default, file.need_restore)
        except Exception as e:
            from logging import getLogger
            getLogger("settings").error(f"Ошибка чтения настроек '{name}': {e}")
            return None

    @staticmethod
    def set(name: str, new: list | dict, data: list[SettingsFile] = DATA):
        try:
            file = Settings._find_file(name, data)
            set_json(file.path, new)
            from logging import getLogger
            getLogger("settings").debug(f"Настройки '{name}' сохранены в {file.path}")
        except Exception as e:
            from logging import getLogger
            getLogger("settings").error(f"Ошибка сохранения настроек '{name}': {e}", exc_info=True)

    @staticmethod
    def edit(name: str, mutator, data: list[SettingsFile] = DATA):
        """Транзакционно изменяет файл настроек без гонок между потоками."""
        file = Settings._find_file(name, data)
        return edit_json(file.path, file.default, mutator, file.need_restore)

    @staticmethod
    def invalidate_cache(name: str | None = None, data: list[SettingsFile] = DATA) -> None:
        if name is None:
            _cache_drop(None)
            return
        try:
            file = Settings._find_file(name, data)
            _cache_drop(file.path)
        except KeyError:
            pass
