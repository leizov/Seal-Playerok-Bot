"""
Модуль для работы с прокси.
Поддерживает IPv4, доменные имена, IPv6 ([addr]:port), схемы http/https/socks4/socks5/socks5h
и форматы host:port, user:pass@host:port, host:port:user:pass (включая ':' и '@' в пароле).
"""

from __future__ import annotations

import ipaddress
import re
from logging import getLogger
from typing import Tuple
from urllib.parse import quote

import requests

logger = getLogger("proxy_utils")

_SUPPORTED_SCHEMES = ("http://", "https://", "socks4://", "socks5://", "socks5h://")
_SOCKS_SCHEMES = ("socks4://", "socks5://", "socks5h://")
_DOMAIN_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)


def _extract_scheme(proxy: str) -> tuple[str, str]:
    raw = str(proxy or "").strip()
    lower = raw.lower()
    for scheme in _SUPPORTED_SCHEMES:
        if lower.startswith(scheme):
            return scheme, raw[len(scheme):].rstrip("/")
    if "://" in raw:
        bad_scheme = raw.split("://", 1)[0]
        raise ValueError(f"Неподдерживаемая схема прокси: {bad_scheme}://")
    return "", raw.rstrip("/")


def _validate_host(host: str) -> str:
    if not host:
        raise ValueError("Пустой адрес хоста")
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1]
        try:
            ipaddress.IPv6Address(inner)
        except ValueError:
            raise ValueError("Неверный формат IPv6 адреса")
        return host

    # Если все сегменты числовые — валидируем строго как IPv4 (отсекаем 999.1.1.1 и 1.2.3.4.5)
    parts = host.split(".")
    if all(part.isdigit() for part in parts):
        if len(parts) != 4 or any(not (0 <= int(part) <= 255) for part in parts):
            raise ValueError("Неверный формат IPv4 адреса")
        return host

    if len(host) > 253 or not _DOMAIN_RE.match(host):
        raise ValueError("Неверный формат доменного имени или IP адреса")
    return host


def _validate_port(port_str: str) -> str:
    if not port_str or not port_str.isdigit():
        raise ValueError("Порт должен быть числом")
    port_num = int(port_str)
    if not (1 <= port_num <= 65535):
        raise ValueError("Порт должен быть в диапазоне 1-65535")
    return str(port_num)


def _split_host_port(address: str) -> tuple[str, str]:
    if not address:
        raise ValueError("Пустой адрес прокси")
    if address.startswith("["):
        end_bracket = address.find("]")
        if end_bracket == -1 or end_bracket + 1 >= len(address) or address[end_bracket + 1] != ":":
            raise ValueError("Для IPv6 используйте формат [адрес]:порт")
        host = address[: end_bracket + 1]
        port = address[end_bracket + 2 :]
    else:
        host, sep, port = address.rpartition(":")
        if not sep:
            raise ValueError("Не указан порт")
    return _validate_host(host), _validate_port(port)


def _parse_proxy_parts(proxy: str) -> tuple[str, str, str, str, str]:
    """
    Разбирает строку прокси на `(scheme, login, password, host, port)`.
    """
    scheme, body = _extract_scheme(proxy)
    if not body or any(ch.isspace() for ch in body):
        raise ValueError("Пустая строка или пробелы в адресе прокси")

    # 1) user:password@host:port (rsplit по '@' поддерживает '@' в пароле)
    if "@" in body:
        creds, address = body.rsplit("@", 1)
        login, sep, password = creds.partition(":")
        if not login or not sep or not password:
            raise ValueError("Укажите логин и пароль в формате login:password@host:port")
        host, port = _split_host_port(address)
        return scheme, login, password, host, port

    # 2) [ipv6]:port или [ipv6]:port:user:password
    if body.startswith("["):
        end_bracket = body.find("]")
        if end_bracket == -1 or end_bracket + 1 >= len(body) or body[end_bracket + 1] != ":":
            raise ValueError("Для IPv6 используйте формат [адрес]:порт")
        host = _validate_host(body[: end_bracket + 1])
        rest = body[end_bracket + 2 :]
        if ":" not in rest:
            port = _validate_port(rest)
            return scheme, "", "", host, port
        rest_parts = rest.split(":", 2)
        if len(rest_parts) == 3 and rest_parts[1] and rest_parts[2]:
            port = _validate_port(rest_parts[0])
            return scheme, rest_parts[1], rest_parts[2], host, port
        raise ValueError("Неверный формат IPv6 прокси")

    # 3) host:port (без авторизации)
    colon_count = body.count(":")
    if colon_count == 1:
        host, port = _split_host_port(body)
        return scheme, "", "", host, port

    # 4) host:port:user:password (пароль может содержать ':')
    if colon_count >= 3:
        host_raw, port_raw, login, password = body.split(":", 3)
        if not login or not password:
            raise ValueError("Укажите логин и пароль в формате host:port:login:password")
        host = _validate_host(host_raw)
        port = _validate_port(port_raw)
        return scheme, login, password, host, port

    raise ValueError("Неверный формат прокси")


def validate_proxy(proxy: str) -> Tuple[str, str, str, str]:
    """
    Проверяет прокси на соответствие формату и возвращает компоненты.

    :param proxy: Прокси строка
    :return: (login, password, host, port)
    :raises ValueError: Если формат прокси некорректен
    """
    try:
        _, login, password, host, port = _parse_proxy_parts(proxy)
        return login, password, host, port
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"Некорректный формат прокси: {e}")


def normalize_proxy(proxy: str) -> str:
    """
    Нормализует прокси в единый формат `user:password@host:port` (или `host:port`).
    Для SOCKS (`socks4://`, `socks5://`, `socks5h://`) сохраняет протокол.

    :param proxy: Исходная прокси строка
    :return: Нормализованная прокси строка
    """
    scheme, login, password, host, port = _parse_proxy_parts(proxy)
    core = f"{login}:{password}@{host}:{port}" if login and password else f"{host}:{port}"
    if scheme in _SOCKS_SCHEMES:
        return f"{scheme}{core}"
    return core


def get_proxy_string_for_request(proxy: str) -> str:
    """
    Преобразует прокси в URL для requests / curl_cffi, экранируя спецсимволы в логине и пароле.
    """
    raw = str(proxy or "").strip()
    if not raw:
        return ""
    try:
        scheme, login, password, host, port = _parse_proxy_parts(raw)
        effective_scheme = scheme if scheme in _SOCKS_SCHEMES else (scheme or "http://")
        if login and password:
            creds = f"{quote(login, safe='')}:{quote(password, safe='')}@"
        else:
            creds = ""
        return f"{effective_scheme}{creds}{host}:{port}"
    except ValueError:
        if raw.lower().startswith(_SUPPORTED_SCHEMES):
            return raw
        return f"http://{raw}"


def format_proxy_display(proxy: str, max_length: int = 40) -> str:
    """
    Форматирует прокси для отображения в UI и логах (скрывает пароль).
    """
    raw = str(proxy or "").strip()
    if not raw:
        return ""
    try:
        scheme, login, password, host, port = _parse_proxy_parts(raw)
        prefix = scheme if scheme in _SOCKS_SCHEMES else ""
        if login and password:
            hidden_pass = "*" * min(max(len(password), 3), 4)
            display = f"{prefix}{login}:{hidden_pass}@{host}:{port}"
        else:
            display = f"{prefix}{host}:{port}"
        if len(display) > max_length:
            display = display[: max_length - 3] + "..."
        return display
    except Exception:
        from core.text import display_proxy

        fallback = display_proxy(raw)
        return fallback[:max_length]


def check_proxy(
    proxy: str,
    timeout: int = 10,
    test_url: str = "https://playerok.com",
    max_retries: int = 3,
) -> bool:
    """
    Проверяет работоспособность прокси.
    Делает до max_retries попыток. Если хотя бы одна успешна — сразу возвращает True.
    """
    proxy_string = get_proxy_string_for_request(proxy)
    masked = format_proxy_display(proxy)
    logger.info(f"Проверка прокси (макс. {max_retries} попыток): {masked}")

    proxies = {
        "http": proxy_string,
        "https": proxy_string,
    }

    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"  Попытка {attempt}/{max_retries}...")
            response = requests.get(test_url, proxies=proxies, timeout=timeout)

            if response.status_code in [200, 403]:
                logger.info(f"  ✓ Успешно (код {response.status_code})")
                logger.info("✓ Прокси работает!")
                return True
            else:
                logger.warning(f"  ⚠ Прокси вернул код {response.status_code}")

        except ImportError:
            logger.error("⚠ Для работы SOCKS прокси нужен пакет PySocks")
            return False
        except requests.exceptions.Timeout:
            logger.warning(f"  ✗ Прокси не ответил за {timeout} секунд (timeout)")
        except requests.exceptions.ProxyError as e:
            logger.warning(f"  ✗ Ошибка прокси: {e}")
        except requests.exceptions.ConnectionError as e:
            logger.warning(f"  ✗ Ошибка соединения: {e}")
        except Exception as e:
            logger.error(f"  ✗ Неизвестная ошибка: {e}")

    logger.warning(f"⚠ Прокси не работает (все {max_retries} попыток неудачны)")
    return False
