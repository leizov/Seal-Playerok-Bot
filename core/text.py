from __future__ import annotations

import logging
import re
from html import escape, unescape


_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_API_KEY_RE = re.compile(r"\bplk_[A-Za-z0-9_-]{6,}\b")
_TG_TOKEN_RE = re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{30,}\b")
_COOKIE_RE = re.compile(r"(?i)\b(token|access|refresh|__ddg\d+_?)=([^;\s\"'<>]+)")
_PROXY_CREDS_RE = re.compile(
    r"((?:https?|socks[45]h?)://)([^\s/@:]+):([^\s/@]+)@",
    re.IGNORECASE,
)
_TG_LINK_RE = re.compile(r'<a\s+href=(["\'])(.*?)\1[^>]*>(.*?)</a>', re.IGNORECASE | re.DOTALL)
_TG_TAG_RE = re.compile(
    r"</?(?:b|strong|i|em|u|ins|s|strike|del|code|pre|blockquote|tg-spoiler|a|span)(?:\s+[^>]*)?>",
    re.IGNORECASE,
)
_exc_formatter = logging.Formatter()


def esc(value) -> str:
    """Безопасное экранирование HTML для Telegram."""
    if value is None:
        return ""
    return escape(str(value), quote=True)


def mask_api_key(key: str | None) -> str:
    raw = str(key or "").strip()
    if not raw:
        return ""
    if len(raw) <= 8:
        return "****"
    prefix = raw[:6] if raw.startswith("plk_") else raw[:4]
    return f"{prefix}••••{raw[-4:]}"


def display_proxy(proxy: str | None) -> str:
    """Отображает прокси без пароля (логин частично скрыт, адрес виден)."""
    raw = str(proxy or "").strip()
    if not raw:
        return ""
    scheme, sep, rest = raw.partition("://")
    if not sep:
        scheme, rest = "", raw
    else:
        scheme += "://"
    if "@" not in rest:
        # Поддержка ненормализованного формата host:port:user:pass
        parts = rest.split(":")
        if len(parts) == 4 and not rest.startswith("[") and parts[1].isdigit():
            host, port, login = parts[0], parts[1], parts[2]
            return f"{scheme}{login[:2]}***:***@{host}:{port}"
        return raw
    creds, address = rest.rsplit("@", 1)
    login = creds.split(":", 1)[0]
    return f"{scheme}{login[:2]}***:***@{address}"


def mask_secrets(text: str | None) -> str:
    """Скрывает токены, API-ключи, куки и пароли прокси в строках логов и ошибок."""
    if not text:
        return ""
    result = str(text)
    if "eyJ" in result:
        result = _JWT_RE.sub("***", result)
    if "plk_" in result:
        result = _API_KEY_RE.sub("plk_***", result)
    if ":" in result:
        result = _TG_TOKEN_RE.sub("***TG_TOKEN***", result)
    if "@" in result and "://" in result:
        result = _PROXY_CREDS_RE.sub(r"\1***:***@", result)
    if "=" in result:
        result = _COOKIE_RE.sub(r"\1=***", result)
    return result


def mask_values(text: str | None, secrets) -> str:
    """Точечно скрывает конкретные секретные строки бота."""
    if not text:
        return ""
    result = str(text)
    for secret in sorted({str(s) for s in (secrets or ()) if s and len(str(s)) >= 6}, key=len, reverse=True):
        for variant in (secret, escape(secret)):
            if variant in result:
                result = result.replace(variant, "***")
    return result


def safe_error(err: Exception | str | None, limit: int = 1000) -> str:
    raw = str(err) if err is not None else ""
    if not raw and isinstance(err, Exception):
        raw = type(err).__name__
    masked = mask_secrets(raw)
    if len(masked) <= limit:
        return masked
    return masked[:limit] + "…"


def _plain_link(match: re.Match) -> str:
    url = match.group(2)
    label = _TG_TAG_RE.sub("", match.group(3))
    if not url or unescape(label).strip() == unescape(url).strip():
        return label or url
    return f"{label} ({url})"


def plain_text(text: str | None) -> str:
    """
    Запасной вид сообщения, если Telegram не принял HTML-разметку:
    убирает теги Telegram, сохраняет ссылки рядом с текстом и оставляет
    пользовательские символы вроде '<3' нетронутыми.
    """
    if not text:
        return ""
    converted = _TG_LINK_RE.sub(_plain_link, str(text))
    return unescape(_TG_TAG_RE.sub("", converted))


class SecretsFilter(logging.Filter):
    """Фильтр для logging, вырезающий секреты из сообщений и трейсбеков."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
        except Exception:
            return True
        masked = mask_secrets(message)
        if masked != message:
            record.msg = masked
            record.args = None
        if record.exc_info or record.exc_text:
            try:
                exc_text = record.exc_text or _exc_formatter.formatException(record.exc_info)
                record.exc_text = mask_secrets(exc_text)
            except Exception:
                pass
        return True
