import os
import sys
import importlib
import uuid
import re
from uuid import UUID
from pathlib import Path
from colorama import Fore
from dataclasses import dataclass
from logging import getLogger

# Импорт путей из центрального модуля
import paths

from __init__ import ACCENT_COLOR
from core.handlers import (
    register_playerok_event_handlers, 
    remove_playerok_event_handlers, 
    call_bot_event
)
from core.utils import install_requirements
from core.exe_loader import PydPluginLoader


logger = getLogger("seal.plugins")


@dataclass
class PluginMeta:
    prefix: str
    version: str
    name: str
    description: str
    authors: str
    links: str

@dataclass
class Plugin:
    uuid: UUID
    enabled: bool
    meta: PluginMeta
    playerok_event_handlers: dict
    telegram_bot_routers: list
    bot_commands: list
    _dir_name: str
    _routers_registered: bool = False  # Флаг, указывающий зарегистрированы ли роутеры в диспетчере


loaded_plugins: list[Plugin] = []


def get_plugins():
    """
    Возвращает загруженные плагины.

    :return: Загруженные плагины
    :rtype: `list` of `core.plugins.Plugin`
    """
    return loaded_plugins


def _normalize_compiled_plugin_stem(path: Path) -> str:
    """
    Приводит имя .pyd/.so плагина к display-name (без cp/cpython хвоста и HWID-суффикса).
    """
    stem = path.stem
    stem = re.sub(r"\.cp\d+-.*$", "", stem)
    stem = re.sub(r"\.cpython-\d+-.*$", "", stem)

    parts = stem.rsplit("_", 1)
    if len(parts) == 2 and len(parts[1]) == 8 and parts[1].isalnum():
        return parts[0]
    return stem


def resolve_plugin_source_path(plugin: Plugin, candidates: list[Path] | None = None) -> Path | None:
    """
    Возвращает путь до исходника плагина в папке plugins/ (папка, .py, .pyd/.so), если найден.
    """
    plugins_dir = Path(paths.PLUGINS_DIR)
    if candidates is None:
        try:
            candidates = list(plugins_dir.iterdir())
        except OSError:
            candidates = []

    # 1) Плагин-папка
    folder_candidate = plugins_dir / plugin._dir_name
    if folder_candidate.is_dir():
        return folder_candidate

    # 2) Прямое совпадение по имени модуля
    for ext in (".py", ".pyd", ".so", ".dll"):
        file_candidate = plugins_dir / f"{plugin._dir_name}{ext}"
        if file_candidate.is_file():
            return file_candidate

    # 3) Скомпилированный плагин (.pyd/.so), где _dir_name хранится как pyd_<display_name>
    if plugin._dir_name.startswith("pyd_"):
        display_name = plugin._dir_name[len("pyd_"):]
        for candidate in candidates:
            if not candidate.is_file():
                continue
            lowered = candidate.name.lower()
            is_compiled = candidate.suffix.lower() == ".pyd" or (
                candidate.suffix.lower() == ".so" and (".cpython-" in lowered or sys.platform != "win32")
            )
            if not is_compiled:
                continue
            if _normalize_compiled_plugin_stem(candidate) == display_name:
                return candidate

    return None


def is_plugin_source_available(plugin: Plugin) -> bool:
    """
    Проверяет, существует ли исходник плагина в папке plugins/.
    """
    return resolve_plugin_source_path(plugin) is not None


def get_visible_plugins() -> list[Plugin]:
    """
    Возвращает плагины, для которых исходники всё ещё существуют в папке plugins/.
    Используется для TG-меню, чтобы скрыть уже удалённые с диска плагины до перезапуска.
    """
    plugins_dir = Path(paths.PLUGINS_DIR)
    try:
        candidates = list(plugins_dir.iterdir())
    except OSError:
        candidates = []

    visible_plugins: list[Plugin] = []
    for plugin in loaded_plugins:
        if resolve_plugin_source_path(plugin, candidates) is not None:
            visible_plugins.append(plugin)
    return visible_plugins


def set_plugins(plugins: list[Plugin]):
    """
    Устанавливает загруженные плагины.

    :param plugins: Новые загруженные плагины
    :type plugins: `list` of `core.plugins.Plugin`
    """
    global loaded_plugins
    loaded_plugins = plugins


def get_plugin_by_uuid(plugin_uuid: UUID) -> Plugin | None:
    """ 
    Получает плагин по UUID.
    
    :param plugin_uuid: UUID плагина.
    :type plugin_uuid: `uuid.UUID`

    :return: Объект плагина.
    :rtype: `core.plugins.Plugin` or `None`
    """
    try: 
        return [plugin for plugin in loaded_plugins if plugin.uuid == plugin_uuid][0]
    except: 
        return None


async def _activate_plugin(plugin: Plugin) -> bool:
    """
    Активирует плагин: регистрирует обработчики событий Playerok.
    
    :param plugin: Плагин для активации
    :type plugin: `core.plugins.Plugin`
    
    Примечание: Роутеры Telegram уже зарегистрированы при инициализации бота.
    Middleware контролирует их активность через флаг enabled.
    """
    global loaded_plugins

    # Регистрируем обработчики событий Playerok
    register_playerok_event_handlers(plugin.playerok_event_handlers)

    try:
        playerok_events = len(plugin.playerok_event_handlers or {})
        playerok_handlers = sum(len(v or []) for v in (plugin.playerok_event_handlers or {}).values())
        tg_routers = len(plugin.telegram_bot_routers or [])
        bot_commands = len(plugin.bot_commands or [])
        playerok_event_names = [
            f"{type(event).__module__}.{type(event).__qualname__}."
            f"{getattr(event, 'name', repr(event))}(value={getattr(event, 'value', None)!r})"
            for event in (plugin.playerok_event_handlers or {})
        ]
        logger.info(
            f"Плагин активирован: {plugin.meta.name} | "
            f"PlayerOK events={playerok_events}, handlers={playerok_handlers}, "
            f"event_keys={playerok_event_names} | "
            f"TG routers={tg_routers} | commands={bot_commands}"
        )
    except Exception:
        pass

    # Помечаем плагин как активный
    # Роутеры уже зарегистрированы при инициализации бота,
    # middleware будет контролировать их выполнение
    plugin.enabled = True
    loaded_plugins[loaded_plugins.index(plugin)] = plugin


async def activate_plugin(plugin_uuid: UUID) -> bool:
    """
    Активирует плагин и добавляет его обработчики.

    :param plugin_uuid: UUID плагина.
    :type plugin_uuid: `uuid.UUID`

    :return: True, если плагин был активирован. False, если не был активирован.
    :rtype: `bool`
    """
    try:
        plugin = get_plugin_by_uuid(plugin_uuid)
        if not plugin:
            logger.error(f"{Fore.LIGHTRED_EX}Плагин с UUID {plugin_uuid} не найден")
            return False
    
        await _activate_plugin(plugin)
        logger.info(f"Плагин {Fore.LIGHTWHITE_EX}{plugin.meta.name} {Fore.WHITE}активирован")
        
        return True
    except Exception as e:
        logger.error(f"{Fore.LIGHTRED_EX}Ошибка при активации плагина {plugin_uuid}: {Fore.WHITE}{e}")
        return False


async def _deactivate_plugin(plugin: Plugin) -> bool:
    """
    Деактивирует плагин: удаляет обработчики и роутеры.
    
    :param plugin: Плагин для деактивации
    :type plugin: `core.plugins.Plugin`
    
    Примечание: Роутеры остаются зарегистрированными в диспетчере,
    но плагин помечается как неактивный. Middleware будет блокировать
    выполнение обработчиков неактивных плагинов.
    """
    global loaded_plugins

    # Удаляем обработчики событий Playerok
    remove_playerok_event_handlers(plugin.playerok_event_handlers)

    # Помечаем плагин как неактивный
    # Роутеры остаются в диспетчере, но middleware будет их блокировать
    plugin.enabled = False
    loaded_plugins[loaded_plugins.index(plugin)] = plugin


async def deactivate_plugin(plugin_uuid: UUID) -> bool:
    """ 
    Деактивирует плагин и удаляет его обработчики.
    
    :param plugin_uuid: UUID плагина.
    :type plugin_uuid: `uuid.UUID`

    :return: True, если плагин был деактивирован. False, если не был деактивирован.
    :rtype: `bool`
    """
    try:
        plugin = get_plugin_by_uuid(plugin_uuid)
        if not plugin:
            logger.error(f"{Fore.LIGHTRED_EX}Плагин с UUID {plugin_uuid} не найден")
            return False
    
        await _deactivate_plugin(plugin)
        logger.info(f"Плагин {Fore.LIGHTWHITE_EX}{plugin.meta.name} {Fore.WHITE}деактивирован")
        
        return True
    except Exception as e:
        logger.error(f"{Fore.LIGHTRED_EX}Ошибка при деактивации плагина {plugin_uuid}: {Fore.WHITE}{e}")
        return False


async def reload_plugin(plugin_uuid: UUID) -> bool:
    """
    Перезагружает плагин: деактивирует, очищает все подмодули плагина в sys.modules
    и импортирует заново. При ошибке импорта откатывает sys.modules и восстанавливает
    предыдущую рабочую версию плагина.

    :param plugin_uuid: UUID плагина.
    :type plugin_uuid: `uuid.UUID`

    :return: True, если плагин был перезагружен. False, если не был перезагружен.
    :rtype: `bool`
    """
    plugin = get_plugin_by_uuid(plugin_uuid)
    if not plugin:
        logger.error(f"{Fore.LIGHTRED_EX}Плагин с UUID {plugin_uuid} не найден")
        return False

    if plugin._dir_name.startswith("pyd_"):
        logger.warning(
            f"{Fore.YELLOW}Скомпилированный плагин {plugin.meta.name} не поддерживает hot-reload — используйте /restart"
        )
        return False

    module_name = f"plugins.{plugin._dir_name}"
    prefix = module_name + "."

    prev_enabled = bool(plugin.enabled)
    prev_handlers = {k: list(v) for k, v in (plugin.playerok_event_handlers or {}).items()}
    prev_routers = list(plugin.telegram_bot_routers or [])
    prev_commands = list(plugin.bot_commands or [])
    prev_meta = plugin.meta

    # Снимок всех загруженных модулей и подмодулей плагина для отката при ошибке
    module_snapshot = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == module_name or name.startswith(prefix)
    }

    try:
        if prev_enabled:
            await _deactivate_plugin(plugin)

        # Удаляем сам модуль и все его подмодули из sys.modules
        for name in list(module_snapshot.keys()):
            sys.modules.pop(name, None)
        importlib.invalidate_caches()

        # Импортируем плагин заново
        module = importlib.import_module(module_name)

        # Обновляем данные плагина из перезагруженного модуля
        if hasattr(module, "PLAYEROK_EVENT_HANDLERS"):
            new_handlers: dict = {}
            for key, funcs in (module.PLAYEROK_EVENT_HANDLERS or {}).items():
                new_handlers.setdefault(key, []).extend(funcs)
            plugin.playerok_event_handlers = new_handlers
        if hasattr(module, "TELEGRAM_BOT_ROUTERS"):
            plugin.telegram_bot_routers = list(module.TELEGRAM_BOT_ROUTERS or [])
        if hasattr(module, "BOT_COMMANDS"):
            if callable(module.BOT_COMMANDS):
                plugin.bot_commands = list(module.BOT_COMMANDS() or [])
            elif isinstance(module.BOT_COMMANDS, list):
                plugin.bot_commands = list(module.BOT_COMMANDS)
        elif hasattr(module, "get_commands"):
            plugin.bot_commands = list(module.get_commands() or [])

        if all(hasattr(module, attr) for attr in ("PREFIX", "VERSION", "NAME", "DESCRIPTION", "AUTHORS", "LINKS")):
            plugin.meta = PluginMeta(
                module.PREFIX,
                module.VERSION,
                module.NAME,
                module.DESCRIPTION,
                module.AUTHORS,
                module.LINKS,
            )

        await _activate_plugin(plugin)
        logger.info(f"Плагин {Fore.LIGHTWHITE_EX}{plugin.meta.name} {Fore.WHITE}перезагружен")
        return True
    except Exception as e:
        logger.error(f"{Fore.LIGHTRED_EX}Ошибка при перезагрузке плагина {plugin_uuid}: {Fore.WHITE}{e}")

        # Откат: вычищаем частично загруженные модули и возвращаем прежний снимок
        for name in list(sys.modules.keys()):
            if name == module_name or name.startswith(prefix):
                sys.modules.pop(name, None)
        sys.modules.update(module_snapshot)
        importlib.invalidate_caches()

        plugin.playerok_event_handlers = prev_handlers
        plugin.telegram_bot_routers = prev_routers
        plugin.bot_commands = prev_commands
        plugin.meta = prev_meta

        if prev_enabled:
            try:
                await _activate_plugin(plugin)
                logger.info(f"{Fore.YELLOW}Откат выполнен: прежняя версия плагина {plugin.meta.name} снова активна")
            except Exception as rollback_err:
                logger.error(
                    f"{Fore.LIGHTRED_EX}Не удалось восстановить плагин {plugin.meta.name} после отката: "
                    f"{Fore.WHITE}{rollback_err}"
                )
        return False


def load_plugins() -> list[Plugin]:
    """Загружает все плагины из папки plugins (папки с __init__.py, одиночные .py файлы и .pyd файлы)."""
    global loaded_plugins
    
    plugins = []
    plugins_path = paths.PLUGINS_DIR
    os.makedirs(plugins_path, exist_ok=True)

    # ═══════════════════════════════════════════════════════════════
    # 1. Загрузка обычных плагинов (папки с __init__.py и одиночные .py файлы)
    # ═══════════════════════════════════════════════════════════════
    for name in os.listdir(plugins_path):
        playerok_event_handlers = {}
        telegram_bot_routers = []
        plugin_path = os.path.join(plugins_path, name)
        
        if os.path.isdir(plugin_path) and "__init__.py" in os.listdir(plugin_path):
            try:
                install_requirements(os.path.join(plugin_path, "requirements.txt"))
                plugin_module = importlib.import_module(f"plugins.{name}")
                
                # Регистрируем обработчики событий бота (INIT и POST_INIT)
                if hasattr(plugin_module, "BOT_EVENT_HANDLERS"):
                    try:
                        _init_count = len((plugin_module.BOT_EVENT_HANDLERS or {}).get("INIT", []) or [])
                        _post_init_count = len((plugin_module.BOT_EVENT_HANDLERS or {}).get("POST_INIT", []) or [])
                        if _init_count or _post_init_count:
                            logger.info(
                                f"Регистрация BOT_EVENT_HANDLERS плагина {name}: "
                                f"INIT={_init_count}, POST_INIT={_post_init_count}"
                            )
                    except Exception:
                        pass
                    for event_type, funcs in plugin_module.BOT_EVENT_HANDLERS.items():
                        if event_type in ["INIT", "POST_INIT"]:
                            from core.handlers import add_bot_event_handler
                            for func in funcs:
                                add_bot_event_handler(event_type, func)
                
                if hasattr(plugin_module, "PLAYEROK_EVENT_HANDLERS"):
                    for key, funcs in plugin_module.PLAYEROK_EVENT_HANDLERS.items():
                        playerok_event_handlers.setdefault(key, []).extend(funcs)
                        
                if hasattr(plugin_module, "TELEGRAM_BOT_ROUTERS"):
                    telegram_bot_routers.extend(plugin_module.TELEGRAM_BOT_ROUTERS)

                bot_commands = []
                if hasattr(plugin_module, "BOT_COMMANDS"):
                    if callable(plugin_module.BOT_COMMANDS):
                        bot_commands = plugin_module.BOT_COMMANDS()
                    elif isinstance(plugin_module.BOT_COMMANDS, list):
                        bot_commands = plugin_module.BOT_COMMANDS
                elif hasattr(plugin_module, "get_commands"):
                    bot_commands = plugin_module.get_commands()

                plugin_data = Plugin(
                    uuid.uuid5(uuid.NAMESPACE_DNS, name),
                    enabled=False,
                    meta=PluginMeta(
                        plugin_module.PREFIX,
                        plugin_module.VERSION,
                        plugin_module.NAME,
                        plugin_module.DESCRIPTION,
                        plugin_module.AUTHORS,
                        plugin_module.LINKS
                    ),
                    playerok_event_handlers=playerok_event_handlers,
                    telegram_bot_routers=telegram_bot_routers,
                    bot_commands=bot_commands,
                    _dir_name=name,
                    _routers_registered=False
                )
                plugins.append(plugin_data)
            except Exception as e:
                import traceback
                logger.error(f"{Fore.LIGHTRED_EX}✗ Ошибка при загрузке плагина {name}: {Fore.WHITE}{e}")
                logger.debug(f"{Fore.LIGHTRED_EX}Traceback:\n{traceback.format_exc()}")
                logger.info(f"{Fore.YELLOW}Бот продолжит работу без плагина {name}")
        
        # Вариант 2: Одиночный .py файл
        elif name.endswith('.py') and name not in ['__init__.py']:
            try:
                module_name = name[:-3]
                plugin_module = importlib.import_module(f"plugins.{module_name}")
                
                playerok_event_handlers = {}
                telegram_bot_routers = []
                
                # Регистрируем обработчики событий бота (INIT и POST_INIT)
                if hasattr(plugin_module, "BOT_EVENT_HANDLERS"):
                    try:
                        _init_count = len((plugin_module.BOT_EVENT_HANDLERS or {}).get("INIT", []) or [])
                        _post_init_count = len((plugin_module.BOT_EVENT_HANDLERS or {}).get("POST_INIT", []) or [])
                        if _init_count or _post_init_count:
                            logger.info(
                                f"Регистрация BOT_EVENT_HANDLERS плагина {module_name}: "
                                f"INIT={_init_count}, POST_INIT={_post_init_count}"
                            )
                    except Exception:
                        pass
                    for event_type, funcs in plugin_module.BOT_EVENT_HANDLERS.items():
                        if event_type in ["INIT", "POST_INIT"]:
                            from core.handlers import add_bot_event_handler
                            for func in funcs:
                                add_bot_event_handler(event_type, func)
                
                if hasattr(plugin_module, "PLAYEROK_EVENT_HANDLERS"):
                    for key, funcs in plugin_module.PLAYEROK_EVENT_HANDLERS.items():
                        playerok_event_handlers.setdefault(key, []).extend(funcs)
                        
                if hasattr(plugin_module, "TELEGRAM_BOT_ROUTERS"):
                    telegram_bot_routers.extend(plugin_module.TELEGRAM_BOT_ROUTERS)

                bot_commands = []
                if hasattr(plugin_module, "BOT_COMMANDS"):
                    if callable(plugin_module.BOT_COMMANDS):
                        bot_commands = plugin_module.BOT_COMMANDS()
                    elif isinstance(plugin_module.BOT_COMMANDS, list):
                        bot_commands = plugin_module.BOT_COMMANDS
                elif hasattr(plugin_module, "get_commands"):
                    bot_commands = plugin_module.get_commands()

                plugin_data = Plugin(
                    uuid.uuid5(uuid.NAMESPACE_DNS, module_name),
                    enabled=False,
                    meta=PluginMeta(
                        plugin_module.PREFIX,
                        plugin_module.VERSION,
                        plugin_module.NAME,
                        plugin_module.DESCRIPTION,
                        plugin_module.AUTHORS,
                        plugin_module.LINKS
                    ),
                    playerok_event_handlers=playerok_event_handlers,
                    telegram_bot_routers=telegram_bot_routers,
                    bot_commands=bot_commands,
                    _dir_name=module_name,
                    _routers_registered=False
                )
                plugins.append(plugin_data)
                logger.info(f"{Fore.LIGHTGREEN_EX}✓ Загружен .py плагин: {module_name}")
            except Exception as e:
                import traceback
                logger.error(f"{Fore.LIGHTRED_EX}✗ Ошибка при загрузке .py плагина {name}: {Fore.WHITE}{e}")
                logger.debug(f"{Fore.LIGHTRED_EX}Traceback:\n{traceback.format_exc()}")
                logger.info(f"{Fore.YELLOW}Бот продолжит работу без плагина {name}")
    
    # ═══════════════════════════════════════════════════════════════
    # 2. Загрузка скомпилированных .pyd плагинов
    # ═══════════════════════════════════════════════════════════════
    try:
        pyd_loader = PydPluginLoader(plugins_dir=Path(plugins_path))
        pyd_plugins = pyd_loader.load_all()
        
        for pyd_name, pyd_info in pyd_plugins.items():
            if pyd_info.status != 'loaded':
                continue
            
            try:
                # Регистрируем обработчики событий бота (INIT и POST_INIT)
                if pyd_info.bot_event_handlers:
                    try:
                        _init_count = len((pyd_info.bot_event_handlers or {}).get("INIT", []) or [])
                        _post_init_count = len((pyd_info.bot_event_handlers or {}).get("POST_INIT", []) or [])
                        if _init_count or _post_init_count:
                            logger.info(
                                f"Регистрация BOT_EVENT_HANDLERS плагина {pyd_name}: "
                                f"INIT={_init_count}, POST_INIT={_post_init_count}"
                            )
                    except Exception:
                        pass
                    for event_type, funcs in pyd_info.bot_event_handlers.items():
                        if event_type in ["INIT", "POST_INIT"]:
                            from core.handlers import add_bot_event_handler
                            for func in funcs:
                                add_bot_event_handler(event_type, func)
                
                # Конвертируем PydPluginInfo в Plugin
                plugin_data = Plugin(
                    uuid.uuid5(uuid.NAMESPACE_DNS, f"pyd_{pyd_name}"),
                    enabled=False,
                    meta=PluginMeta(
                        pyd_info.meta.get('prefix', f'[{pyd_name}]'),
                        pyd_info.meta.get('version', '1.0.0'),
                        pyd_info.meta.get('name', pyd_name),
                        pyd_info.meta.get('description', 'Compiled .pyd plugin'),
                        pyd_info.meta.get('authors', 'Unknown'),
                        pyd_info.meta.get('links', '')
                    ),
                    playerok_event_handlers=pyd_info.playerok_event_handlers,
                    telegram_bot_routers=pyd_info.telegram_bot_routers,
                    bot_commands=pyd_info.bot_commands,
                    _dir_name=f"pyd_{pyd_name}",
                    _routers_registered=False
                )
                plugins.append(plugin_data)
                logger.info(f"{Fore.LIGHTGREEN_EX}✓ Загружен .pyd плагин: {pyd_name}")
            except Exception as e:
                import traceback
                logger.error(f"{Fore.LIGHTRED_EX}✗ Ошибка при обработке .pyd плагина {pyd_name}: {Fore.WHITE}{e}")
                logger.debug(f"{Fore.LIGHTRED_EX}Traceback:\n{traceback.format_exc()}")
    except Exception as e:
        import traceback
        logger.error(f"{Fore.LIGHTRED_EX}✗ Ошибка при загрузке .pyd плагинов: {Fore.WHITE}{e}")
        logger.debug(f"{Fore.LIGHTRED_EX}Traceback:\n{traceback.format_exc()}")
    
    return plugins


def _format_string(count: int):
    last_num = int(str(count)[-1])
    if last_num == 1: 
        return f"Подключен {Fore.LIGHTCYAN_EX}{count} плагин"
    elif 2 <= last_num <= 4: 
        return f"Подключено {Fore.LIGHTCYAN_EX}{count} плагина"
    elif 5 <= last_num <= 9 or last_num == 0: 
        return f"Подключено {Fore.LIGHTCYAN_EX}{count} плагинов"


async def connect_plugins(plugins: list[Plugin]):
    """
    Подключает загруженные плагины.
    
    :param plugins: Загруженные плагины
    :type plugins: `list` of `core.plugins.Plugin`
    """
    global loaded_plugins

    for plugin in plugins:
        try:
            await _activate_plugin(plugin)
        except Exception as e:
            import traceback
            logger.error(f"{Fore.LIGHTRED_EX}✗ Ошибка при подключении плагина {plugin.meta.name}: {Fore.WHITE}{e}")
            logger.debug(f"{Fore.LIGHTRED_EX}Traceback:\n{traceback.format_exc()}")
            logger.info(f"{Fore.YELLOW}Бот продолжит работу без плагина {plugin.meta.name}")
    
    connected_plugins = [plugin for plugin in loaded_plugins if plugin.enabled]
    names = [f"{Fore.YELLOW}{plugin.meta.name} {Fore.LIGHTWHITE_EX}{plugin.meta.version}" for plugin in connected_plugins]
    if names:
        logger.info(f'{ACCENT_COLOR}{_format_string(len(connected_plugins))}: {f"{Fore.WHITE}, ".join(names)}')


MAX_PLUGIN_ZIP_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 МБ
MAX_PLUGIN_ZIP_FILES = 2000
_IGNORED_ZIP_PARTS = {"__MACOSX", "__pycache__"}
_IGNORED_ZIP_FILENAMES = {".DS_Store", "Thumbs.db"}
_IGNORED_ZIP_SUFFIXES = {".pyc", ".pyo"}
_SINGLE_FILE_PLUGIN_SUFFIXES = {".py", ".pyd", ".so", ".dll"}


def _sanitize_plugin_package_name(raw_name: str) -> str:
    """Нормализует имя папки плагина до валидного имени Python-пакета."""
    import keyword

    cleaned = re.sub(r"[\s\-]+", "_", str(raw_name or "").strip())
    if (
        not cleaned
        or cleaned.startswith(".")
        or cleaned == "__pycache__"
        or not cleaned.isidentifier()
        or keyword.iskeyword(cleaned)
    ):
        raise ValueError(
            f"Недопустимое имя папки плагина «{raw_name}»: "
            "используйте латинские буквы, цифры и подчёркивание (как имя Python-пакета)."
        )
    return cleaned


def _parse_zip_member_parts(raw_name: str) -> tuple[str, ...]:
    """Разбирает путь внутри ZIP с защитой от zip-slip и абсолютных путей."""
    from pathlib import PurePosixPath

    normalized = str(raw_name or "").replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~"):
        raise ValueError(f"Небезопасный абсолютный путь в архиве: {raw_name}")
    parts = PurePosixPath(normalized).parts
    if not parts:
        return ()
    if ":" in parts[0] or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Небезопасный путь в архиве: {raw_name}")
    return parts


def _is_ignored_zip_member(parts: tuple[str, ...]) -> bool:
    if not parts:
        return True
    if any(part in _IGNORED_ZIP_PARTS for part in parts):
        return True
    basename = parts[-1]
    if basename in _IGNORED_ZIP_FILENAMES:
        return True
    if Path(basename).suffix.lower() in _IGNORED_ZIP_SUFFIXES:
        return True
    return False


def install_plugin_zip(
    zip_bytes: bytes,
    archive_name: str,
    plugins_dir: Path | str | None = None,
) -> dict:
    """
    Безопасно распаковывает ZIP-архив плагина в директорию ``plugins/``.

    Поддерживаемые структуры архива:
    1. Стандартный экспорт папки плагина: ``my_plugin/__init__.py`` (+ остальные файлы).
    2. Плоский архив: ``__init__.py`` в корне архива (имя папки берётся из имени ``.zip``).
    3. Двойная обёртка (например, архив с GitHub): ``repo-main/my_plugin/__init__.py``.
    4. Одиночный файл плагина (``.py``, ``.pyd``, ``.so``, ``.dll``) внутри архива.

    Выполняет проверки на zip-slip, симлинки, лимиты размера/числа файлов,
    распаковывает во временную директорию и атомарно заменяет существующую папку (с откатом при ошибке).
    """
    import io
    import shutil
    import stat
    import tempfile
    import zipfile

    if not zip_bytes:
        raise ValueError("ZIP-архив пустой.")

    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
    except zipfile.BadZipFile as e:
        raise ValueError("Файл повреждён или не является корректным ZIP-архивом.") from e

    with zf:
        entries: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        for info in zf.infolist():
            if info.is_dir():
                continue
            mode_bits = (info.external_attr >> 16) & 0o170000
            if stat.S_ISLNK(mode_bits):
                raise ValueError("Архив содержит символические ссылки — установка отклонена.")
            parts = _parse_zip_member_parts(info.filename)
            if _is_ignored_zip_member(parts):
                continue
            entries.append((info, parts))
            if len(entries) > MAX_PLUGIN_ZIP_FILES:
                raise ValueError(f"В архиве слишком много файлов (лимит: {MAX_PLUGIN_ZIP_FILES}).")

        if not entries:
            raise ValueError("ZIP-архив пустой или не содержит файлов плагина.")

        path_set = {parts for _, parts in entries}
        top_dirs = {parts[0] for _, parts in entries if len(parts) >= 2}
        root_files = [parts for _, parts in entries if len(parts) == 1]

        install_kind: str | None = None
        selected: list[tuple[zipfile.ZipInfo, tuple[str, ...]]] = []
        target_name = ""

        # 1) Плоский архив: __init__.py прямо в корне
        if ("__init__.py",) in path_set:
            install_kind = "folder"
            target_name = _sanitize_plugin_package_name(Path(archive_name).stem)
            selected = list(entries)

        # 2) Одна корневая папка (стандартный экспорт плагина-папки или обёртка GitHub)
        elif len(top_dirs) == 1 and not root_files:
            outer = next(iter(top_dirs))
            if (outer, "__init__.py") in path_set:
                install_kind = "folder"
                target_name = _sanitize_plugin_package_name(outer)
                selected = [(info, parts[1:]) for info, parts in entries]
            else:
                init_subdirs = sorted({
                    parts[1]
                    for _, parts in entries
                    if len(parts) >= 3 and parts[0] == outer and parts[2] == "__init__.py"
                })
                if len(init_subdirs) == 1:
                    inner = init_subdirs[0]
                    install_kind = "folder"
                    target_name = _sanitize_plugin_package_name(inner)
                    selected = [
                        (info, parts[2:])
                        for info, parts in entries
                        if len(parts) >= 3 and parts[0] == outer and parts[1] == inner
                    ]

        # 3) Одиночный файл плагина (.py / .pyd / .so / .dll) внутри архива
        if install_kind is None:
            plugin_files = [
                (info, parts)
                for info, parts in entries
                if parts[-1].lower() != "__init__.py"
                and Path(parts[-1]).suffix.lower() in _SINGLE_FILE_PLUGIN_SUFFIXES
                and (len(parts) == 1 or (len(parts) == 2 and len(top_dirs) == 1 and not root_files))
            ]
            other_code_files = [
                parts
                for _, parts in entries
                if Path(parts[-1]).suffix.lower() in _SINGLE_FILE_PLUGIN_SUFFIXES
            ]
            if len(plugin_files) == 1 and len(other_code_files) == 1:
                install_kind = "file"
                info_one, parts_one = plugin_files[0]
                target_name = os.path.basename(parts_one[-1])
                selected = [(info_one, (target_name,))]

        if install_kind is None or not selected:
            raise ValueError(
                "В ZIP-архиве не найден плагин. Для плагина-папки внутри архива "
                "должен быть файл __init__.py (в корне или в папке плагина)."
            )

        plugins_root = Path(plugins_dir or paths.PLUGINS_DIR).resolve()
        plugins_root.mkdir(parents=True, exist_ok=True)
        stage_dir = Path(tempfile.mkdtemp(prefix=".seal_plugin_zip_", dir=str(plugins_root)))

        try:
            payload_dir = stage_dir / "payload"
            payload_dir.mkdir(parents=True, exist_ok=True)
            payload_root = payload_dir.resolve()

            total_written = 0
            for info, rel_parts in selected:
                dest_file = (payload_root.joinpath(*rel_parts)).resolve()
                if payload_root != dest_file and payload_root not in dest_file.parents:
                    raise ValueError(f"Небезопасный путь распаковки: {'/'.join(rel_parts)}")
                dest_file.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, open(dest_file, "wb") as dst:
                    while True:
                        chunk = src.read(65536)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > MAX_PLUGIN_ZIP_UNCOMPRESSED_BYTES:
                            raise ValueError(
                                f"Распакованный архив превышает лимит "
                                f"({MAX_PLUGIN_ZIP_UNCOMPRESSED_BYTES // (1024 * 1024)} МБ)."
                            )
                        dst.write(chunk)

            if install_kind == "folder":
                dest_dir = (plugins_root / target_name).resolve()
                if plugins_root not in dest_dir.parents:
                    raise ValueError("Некорректный путь установки плагина.")
                if dest_dir.exists() and not dest_dir.is_dir():
                    raise ValueError(
                        f"Невозможно установить плагин-папку «{target_name}»: "
                        f"в plugins/ уже существует файл с таким именем."
                    )

                replaced = dest_dir.exists()
                backup_dir = stage_dir / "__backup_old__"
                if replaced:
                    try:
                        shutil.move(str(dest_dir), str(backup_dir))
                    except PermissionError as e:
                        raise ValueError(
                            f"Не удалось заменить папку «{target_name}» — файлы заняты процессом. "
                            "Удалите старый плагин и повторите загрузку."
                        ) from e
                try:
                    shutil.move(str(payload_dir), str(dest_dir))
                except Exception:
                    if replaced and backup_dir.exists() and not dest_dir.exists():
                        try:
                            shutil.move(str(backup_dir), str(dest_dir))
                        except Exception:
                            pass
                    raise

                logger.info(
                    "📦 Плагин-папка %s %s из ZIP-архива %s (файлов: %d)",
                    target_name,
                    "обновлён" if replaced else "установлен",
                    archive_name,
                    len(selected),
                )
                return {
                    "kind": "folder",
                    "name": target_name,
                    "path": dest_dir,
                    "files_count": len(selected),
                    "replaced": replaced,
                }

            # install_kind == "file"
            dest_file = (plugins_root / target_name).resolve()
            if plugins_root not in dest_file.parents:
                raise ValueError("Некорректный путь установки плагина.")
            if dest_file.exists() and dest_file.is_dir():
                raise ValueError("Невозможно перезаписать директорию файлом плагина.")

            replaced = dest_file.exists()
            os.replace(payload_dir / target_name, dest_file)
            logger.info(
                "📦 Файл плагина %s %s из ZIP-архива %s",
                target_name,
                "обновлён" if replaced else "установлен",
                archive_name,
            )
            return {
                "kind": "file",
                "name": target_name,
                "path": dest_file,
                "files_count": 1,
                "replaced": replaced,
            }
        finally:
            shutil.rmtree(stage_dir, ignore_errors=True)

