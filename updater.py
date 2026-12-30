from __future__ import annotations

import io
import os
import re
import shutil
import threading
import zipfile
from logging import getLogger
from typing import Any

import requests
from colorama import Fore

# Импорт путей из центрального модуля
import paths

from __init__ import SKIP_UPDATES, VERSION
from core.utils import restart

try:
    from packaging.version import InvalidVersion, Version as _PackagingVersion
except Exception:
    _PackagingVersion = None
    InvalidVersion = ValueError


REPO = "leizov/Seal-Playerok-Bot"
logger = getLogger("seal.updater")

UPDATE_DIR = ".temp_update"
BACKUP_DIR = ".update_backup"

# Пользовательские данные и служебные папки обновление никогда не перезаписывает и не удаляет
# (bot_images — системные ассеты репозитория: стартовые баннеры, шрифты, аватарки;
# пользовательские картинки чатов хранятся в bot_settings/chat_images/)
KEEP = {
    "bot_settings",
    "bot_data",
    "plugins",
    "storage",
    "logs",
    ".git",
    ".private.git",
    ".claude",
    ".venv",
    "venv",
    UPDATE_DIR,
    BACKUP_DIR,
}

_install_lock = threading.Lock()
_notified_tag: str | None = None


def _parse_version_fallback(raw: str) -> tuple[int, ...] | None:
    clean = str(raw or "").strip().lstrip("vV")
    if not clean or re.search(r"(alpha|beta|rc|dev|pre)", clean, re.IGNORECASE):
        return None
    if not re.fullmatch(r"\d+(?:\.\d+)*", clean):
        return None
    return tuple(int(part) for part in clean.split("."))


def parse_version(raw: Any):
    """Разбирает строку версии (с поддержкой packaging.version.Version и безопасным фолбэком)."""
    text = str(raw or "").strip()
    if not text:
        return None
    if _PackagingVersion is not None:
        try:
            return _PackagingVersion(text)
        except (InvalidVersion, TypeError):
            return None
    return _parse_version_fallback(text)


def release_version(release: dict):
    if not isinstance(release, dict):
        return None
    return parse_version(release.get("tag_name"))


def _is_prerelease_version(ver) -> bool:
    if ver is None:
        return True
    return bool(getattr(ver, "is_prerelease", False) or getattr(ver, "is_devrelease", False))


def get_latest_release(releases: list[dict]) -> dict | None:
    """
    Выбирает последний стабильный релиз:
    черновики (draft), пререлизы (prerelease) и невалидные теги пропускаются.
    """
    latest_ver = None
    latest_rel = None
    for rel in releases or []:
        if not isinstance(rel, dict):
            continue
        if rel.get("draft") or rel.get("prerelease"):
            continue
        ver = release_version(rel)
        if ver is None or _is_prerelease_version(ver):
            continue
        if latest_ver is None or ver > latest_ver:
            latest_ver = ver
            latest_rel = rel
    return latest_rel


def _fetch_releases() -> list[dict]:
    headers = {"User-Agent": "SealPlayerokBot-Updater"}
    response = requests.get(
        f"https://api.github.com/repos/{REPO}/releases",
        headers=headers,
        timeout=15,
    )

    try:
        releases = response.json()
    except Exception:
        raise Exception(f"Ошибка запроса к GitHub API: {response.status_code}")

    if isinstance(releases, dict) and releases.get("message"):
        raise Exception(f"GitHub API: {releases.get('message')}")

    if not isinstance(releases, list):
        raise Exception("GitHub API вернул неожиданный формат ответа")

    return releases


def get_update_status() -> dict[str, Any]:
    """
    Проверяет, доступно ли обновление, но не устанавливает его.

    Возвращаемые статусы:
    - no_releases
    - version_not_found
    - up_to_date
    - update_available
    - error
    """
    global _notified_tag

    result: dict[str, Any] = {
        "status": "error",
        "current_version": VERSION,
        "latest_version": None,
        "latest_release": None,
        "error": None,
    }

    try:
        releases = _fetch_releases()

        if not releases:
            logger.info("В репозитории пока нет релизов.")
            result["status"] = "no_releases"
            return result

        latest_release = get_latest_release(releases)
        if latest_release is None:
            logger.info("В репозитории нет стабильных релизов, доступных для установки.")
            result["status"] = "no_releases"
            return result

        latest_version = latest_release.get("tag_name")
        versions = [
            release.get("tag_name")
            for release in releases
            if isinstance(release, dict) and not release.get("draft")
        ]

        result["latest_release"] = latest_release
        result["latest_version"] = latest_version
        _notified_tag = latest_version

        current_ver = parse_version(VERSION)
        latest_ver = release_version(latest_release)

        if VERSION not in versions:
            if current_ver is not None and latest_ver is not None and current_ver >= latest_ver:
                logger.info(f"У вас установлена актуальная версия: {Fore.LIGHTWHITE_EX}{VERSION}")
                result["status"] = "up_to_date"
                return result
            logger.info(
                f"Вашей версии {Fore.LIGHTWHITE_EX}{VERSION} {Fore.WHITE}нету в релизах репозитория. "
                f"Последняя версия: {Fore.LIGHTWHITE_EX}{latest_version}"
            )
            result["status"] = "version_not_found"
            return result

        if current_ver is not None and latest_ver is not None:
            if current_ver >= latest_ver:
                logger.info(f"У вас установлена последняя версия: {Fore.LIGHTWHITE_EX}{VERSION}")
                result["status"] = "up_to_date"
                return result
        elif VERSION == latest_version:
            logger.info(f"У вас установлена последняя версия: {Fore.LIGHTWHITE_EX}{VERSION}")
            result["status"] = "up_to_date"
            return result

        logger.info(f"{Fore.YELLOW}Доступна новая версия: {Fore.LIGHTWHITE_EX}{latest_version}")
        result["status"] = "update_available"
        return result
    except Exception as e:
        logger.error(
            f"{Fore.LIGHTRED_EX}При проверке на наличие обновлений произошла ошибка: {Fore.WHITE}{e}"
        )
        logger.info(f"{Fore.YELLOW}Бот продолжит работу без обновления.")
        result["status"] = "error"
        result["error"] = str(e)
        return result


def install_release_update(release_info: dict, restart_on_success: bool = True) -> dict[str, Any]:
    """
    Скачивает и устанавливает конкретный релиз обновления.

    Возвращаемые статусы:
    - updated
    - download_failed
    - install_failed
    - error
    """
    latest_version = release_info.get("tag_name")
    result: dict[str, Any] = {
        "status": "error",
        "latest_version": latest_version,
        "latest_release": release_info,
        "error": None,
    }

    try:
        logger.info(
            f"Скачиваю обновление: {Fore.LIGHTWHITE_EX}{release_info.get('html_url', latest_version)}"
        )
        update_bytes = download_update(release_info)
        if not update_bytes:
            result["status"] = "download_failed"
            return result

        if not install_update(release_info, update_bytes):
            result["status"] = "install_failed"
            return result

        logger.info(
            f"{Fore.YELLOW}Обновление {Fore.LIGHTWHITE_EX}{latest_version} "
            f"{Fore.YELLOW}было успешно установлено."
        )
        result["status"] = "updated"

        if restart_on_success:
            restart()

        return result
    except Exception as e:
        logger.error(f"{Fore.LIGHTRED_EX}Ошибка установки обновления: {Fore.WHITE}{e}")
        result["status"] = "error"
        result["error"] = str(e)
        return result


def check_for_updates() -> dict[str, Any]:
    """
    Проверяет проект GitHub на наличие новых обновлений.
    Если вышел новый релиз — скачивает и устанавливает обновление.
    """
    status = get_update_status()
    if status["status"] != "update_available":
        return status

    if SKIP_UPDATES:
        logger.info(
            f"Пропускаю установку обновления. Если вы хотите автоматически скачивать обновления, "
            f"измените значение {Fore.LIGHTWHITE_EX}SKIP_UPDATES{Fore.WHITE} на {Fore.YELLOW}False "
            f"{Fore.WHITE}в файле инициализации {Fore.LIGHTWHITE_EX}(__init__.py)"
        )
        return {**status, "status": "skip_updates"}

    return install_release_update(status["latest_release"], restart_on_success=True)


def download_update(release_info: dict) -> bytes | None:
    """
    Получает файлы обновления.

    :param release_info: Информация о GitHub релизе.
    :type release_info: `dict`

    :return: Содержимое файлов.
    :rtype: `bytes`
    """
    try:
        logger.info(f"Загружаю обновление {release_info['tag_name']}...")
        zip_url = release_info["zipball_url"]
        zip_response = requests.get(zip_url, timeout=(10, 180))
        if zip_response.status_code != 200:
            raise Exception(
                f"При скачивании архива обновления произошла ошибка: {zip_response.status_code}"
            )
        if not zip_response.content:
            raise Exception("Архив обновления пустой")
        return zip_response.content
    except Exception as e:
        logger.error(
            f"{Fore.LIGHTRED_EX}При скачивании обновления произошла ошибка: {Fore.WHITE}{e}"
        )
        return None


def _archive_files(archive_root: str) -> list[str]:
    """Возвращает относительные пути всех файлов из архива (исключая __pycache__ и KEEP)."""
    files: list[str] = []
    for root, dirs, names in os.walk(archive_root):
        rel_root = os.path.relpath(root, archive_root)
        dirs[:] = [
            d
            for d in dirs
            if d != "__pycache__" and not (rel_root == "." and d.lower() in KEEP)
        ]
        for name in names:
            if rel_root == "." and name.lower() in KEEP:
                continue
            files.append(os.path.normpath(os.path.join(rel_root, name)))
    return files


def _stale_code_files(new_files: list[str], root_dir: str | None = None) -> list[str]:
    """
    Ищет устаревшие .py-файлы в кодовых пакетах проекта, которых больше нет в новой версии:
    иначе старый модуль может подхватиться при импорте и сломать запуск.
    """
    base_dir = root_dir or paths.ROOT_DIR
    new_norm = {os.path.normcase(os.path.normpath(f)) for f in new_files}
    code_dirs = {
        f.split(os.sep)[0]
        for f in new_files
        if os.sep in f and f.endswith(".py") and f.split(os.sep)[0].lower() not in KEEP
    }
    stale: list[str] = []
    for top in sorted(code_dirs):
        top_abs = os.path.join(base_dir, top)
        if not os.path.isdir(top_abs):
            continue
        for root, dirs, names in os.walk(top_abs):
            dirs[:] = [d for d in dirs if d != "__pycache__"]
            rel_dir = os.path.relpath(root, base_dir)
            for name in names:
                if not name.endswith(".py"):
                    continue
                rel = os.path.normpath(os.path.join(rel_dir, name))
                if os.path.normcase(rel) not in new_norm:
                    stale.append(rel)
    return stale


def _rollback(done: list[tuple[str, str | None]], root_dir: str) -> bool:
    """Откатывает все уже изменённые/удалённые файлы из резервной копии."""
    ok = True
    for rel, backup in reversed(done):
        dst = os.path.join(root_dir, rel)
        try:
            if backup and os.path.isfile(backup):
                os.makedirs(os.path.dirname(dst) or root_dir, exist_ok=True)
                shutil.copy2(backup, dst)
            elif backup is None and os.path.isfile(dst):
                os.remove(dst)
        except Exception as e:
            ok = False
            logger.error(f"{Fore.LIGHTRED_EX}Не удалось вернуть файл {rel}: {Fore.WHITE}{e}")
    return ok


def _safe_replace_file(src: str, dst: str) -> None:
    os.makedirs(os.path.dirname(dst) or ".", exist_ok=True)
    if os.path.exists(dst):
        try:
            os.remove(dst)
        except PermissionError:
            os.chmod(dst, 0o644)
            os.remove(dst)
    shutil.copy2(src, dst)


def install_update(release_info: dict, content: bytes, root_dir: str | None = None) -> bool:
    """
    Устанавливает файлы обновления в текущий проект с полным бэкапом (.update_backup),
    удалением устаревших .py-файлов и автоматическим откатом при любой ошибке.

    :param release_info: Информация о GitHub релизе.
    :type release_info: `dict`

    :param content: Содержимое ZIP-архива релиза.
    :type content: `bytes`

    :param root_dir: Корневая директория установки (по умолчанию `paths.ROOT_DIR`).
    :type root_dir: `str` or `None`
    """
    if not _install_lock.acquire(blocking=False):
        logger.warning("Обновление уже устанавливается — повторный запуск отклонён")
        return False

    base_dir = os.path.abspath(root_dir or paths.ROOT_DIR)
    temp_dir = os.path.join(base_dir, UPDATE_DIR)
    backup_dir = os.path.join(base_dir, BACKUP_DIR)
    keep_backup = False

    shutil.rmtree(temp_dir, ignore_errors=True)
    shutil.rmtree(backup_dir, ignore_errors=True)

    try:
        logger.info(f"Устанавливаю обновление {release_info.get('tag_name', '?')}...")
        with zipfile.ZipFile(io.BytesIO(content), "r") as zip_ref:
            zip_ref.extractall(temp_dir)

        roots = [
            d for d in os.listdir(temp_dir) if os.path.isdir(os.path.join(temp_dir, d))
        ]
        if len(roots) != 1:
            raise Exception("В архиве нет корневой папки!")
        archive_root = os.path.join(temp_dir, roots[0])
        if not all(os.path.isfile(os.path.join(archive_root, f)) for f in ("bot.py", "__init__.py")):
            raise Exception("В архиве отсутствуют основные файлы бота (bot.py / __init__.py)")

        files = _archive_files(archive_root)
        stale = _stale_code_files(files, root_dir=base_dir)
        removed = set(stale)
        done: list[tuple[str, str | None]] = []

        try:
            for rel in files + stale:
                dst = os.path.join(base_dir, rel)
                backup: str | None = None
                if os.path.isfile(dst):
                    backup = os.path.join(backup_dir, rel)
                    os.makedirs(os.path.dirname(backup), exist_ok=True)
                    shutil.copy2(dst, backup)
                done.append((rel, backup))

                if rel in removed:
                    if os.path.isfile(dst):
                        try:
                            os.remove(dst)
                        except PermissionError:
                            os.chmod(dst, 0o644)
                            os.remove(dst)
                else:
                    _safe_replace_file(os.path.join(archive_root, rel), dst)
        except BaseException:
            if not _rollback(done, base_dir):
                keep_backup = True
                logger.error(
                    f"{Fore.LIGHTRED_EX}Часть файлов вернуть не удалось — прошлая версия сохранена в "
                    f"{Fore.WHITE}{os.path.abspath(backup_dir)}"
                )
            raise

        if stale:
            logger.info(
                f"Удалены устаревшие файлы прошлой версии: {Fore.LIGHTWHITE_EX}{', '.join(stale)}"
            )
        return True
    except Exception as e:
        logger.error(f"{Fore.LIGHTRED_EX}При установке обновления произошла ошибка: {Fore.WHITE}{e}")
        return False
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)
        if not keep_backup:
            shutil.rmtree(backup_dir, ignore_errors=True)
        _install_lock.release()
