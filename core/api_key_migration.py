"""
Уникальная логика и тексты Seal Playerok Bot для перехода с cookies на официальный API-ключ Playerok.

Расписание напоминаний Seal (по МСК):
- 1 раз сразу после рестарта бота (если вход всё ещё выполнен по cookies);
- далее раз в неделю (каждые 7 дней), пока до отключения cookies остаётся больше недели;
- когда остаётся неделя или меньше (≤ 7 дней до 31.01.2027 и после) — раз в день.
"""
from __future__ import annotations

import json
import os
from datetime import date, datetime, timedelta, timezone
from typing import Any

import paths

COOKIE_DEPRECATION_DATE = date(2027, 1, 31)
API_KEY_REMINDER_CHECK_SECONDS = 3600  # проверка раз в час (после стартового уведомления)
WEEKLY_INTERVAL_DAYS = 7
FINAL_URGENT_DAYS = 7

SEAL_NOTICE_STATE_FILE = os.path.join(paths.BOT_DATA_DIR, "seal_api_key_notice.json")
_MSK_TZ = timezone(timedelta(hours=3))


def msk_now() -> datetime:
    return datetime.now(_MSK_TZ).replace(tzinfo=None)


def plural_days(n: int) -> str:
    n = abs(int(n))
    if n % 10 == 1 and n % 100 != 11:
        return "день"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "дня"
    return "дней"


def reminder_interval_days(days_left: int) -> int:
    """Интервал между напоминаниями: раз в неделю до последней недели, затем раз в день."""
    if days_left <= FINAL_URGENT_DAYS:
        return 1
    return WEEKLY_INTERVAL_DAYS


def load_notice_state(state_file: str | None = None) -> dict[str, Any]:
    path = state_file or SEAL_NOTICE_STATE_FILE
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_notice_state(data: dict[str, Any], state_file: str | None = None) -> None:
    path = state_file or SEAL_NOTICE_STATE_FILE
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def should_send_reminder(
    now_msk: datetime | None = None,
    *,
    state_file: str | None = None,
    force: bool = False,
) -> tuple[bool, int]:
    """
    Проверяет, пора ли отправить напоминание.
    При ``force=True`` (первое уведомление после рестарта бота) всегда возвращает ``(True, days_left)``.
    Возвращает ``(should_send, days_left)``.
    """
    now = now_msk or msk_now()
    today = now.date()
    days_left = (COOKIE_DEPRECATION_DATE - today).days

    if force:
        return True, days_left

    state = load_notice_state(state_file)
    last_sent_raw = str(state.get("last_sent") or "").strip()
    if last_sent_raw:
        try:
            last_sent = date.fromisoformat(last_sent_raw)
            if (today - last_sent).days < reminder_interval_days(days_left):
                return False, days_left
        except ValueError:
            pass

    return True, days_left


def mark_reminder_sent(today: date | None = None, *, state_file: str | None = None) -> dict[str, Any]:
    day = today or msk_now().date()
    state = load_notice_state(state_file)
    state["last_sent"] = day.isoformat()
    state["sent_count"] = int(state.get("sent_count", 0) or 0) + 1
    save_notice_state(state, state_file)
    return state


def build_reminder_content(days_left: int) -> tuple[str, str]:
    """
    Возвращает ``(title, body)`` в фирменном стиле Seal.
    Тон и акцент зависят от того, сколько времени осталось до 31.01.2027.
    """
    cutoff = COOKIE_DEPRECATION_DATE.strftime("%d.%m.%Y")
    if days_left < 0:
        title = "🚨 Тюленьчик всё ещё на cookies — пора переключиться"
        lead = (
            f"Официальный срок входа по cookies (<b>{cutoff}</b>) уже позади — "
            "Playerok может закрыть сессию в любую минуту, и авто-выдача остановится."
        )
    elif days_left == 0:
        title = "🚨 Последний день работы по cookies"
        lead = (
            f"Сегодня (<b>{cutoff}</b>) последний день, когда Playerok принимает авторизацию через cookies. "
            "Переведите бота на API-ключ прямо сейчас, чтобы продажи не встали."
        )
    elif days_left <= FINAL_URGENT_DAYS:
        title = f"🚨 До отключения cookies — {days_left} {plural_days(days_left)}"
        lead = (
            f"После <b>{cutoff}</b> вход по cookies перестанет работать. "
            "Переключение на API-ключ занимает меньше минуты и не сбрасывает настройки бота."
        )
    else:
        title = "🦭 Пора пересадить тюленя на API-ключ"
        lead = (
            f"Сейчас бот подключён через cookies — Playerok отключит их после <b>{cutoff}</b> "
            f"(осталось <b>{days_left} {plural_days(days_left)}</b>).\n\n"
            "✨ <b>Почему лучше перейти заранее:</b>\n"
            "• не нужно обновлять cookies и подбирать User-Agent;\n"
            "• соединение с Playerok стабильнее и без внезапных разлогинов."
        )

    steps = (
        "\n\n<b>Как переключиться за минуту:</b>\n"
        "1. Зайдите на <a href=\"https://playerok.com/api-keys\">playerok.com/api-keys</a> под рабочим аккаунтом.\n"
        "2. Создайте новый ключ со сроком <b>«Бессрочно»</b> и скопируйте его (<code>plk_...</code>).\n"
        "3. Нажмите кнопку ниже и отправьте ключ — бот проверит его и сохранит."
    )
    return title, lead + steps


def seal_api_key_enter_prompt() -> str:
    """Единый текст подсказки при вводе API-ключа в Seal."""
    cutoff = COOKIE_DEPRECATION_DATE.strftime("%d.%m.%Y")
    return (
        "🦭🔑 <b>Подключение официального API-ключа Playerok</b>\n\n"
        "<b>Как получить ключ:</b>\n"
        "1. Откройте <a href=\"https://playerok.com/api-keys\">playerok.com/api-keys</a> в аккаунте, на котором работает бот.\n"
        "2. Выпустите ключ и выберите срок <b>«Бессрочно»</b>.\n"
        "3. Скопируйте ключ целиком (начинается с <code>plk_</code> — сайт показывает его один раз) и отправьте сюда.\n\n"
        "🌊 <b>Что важно знать:</b>\n"
        "• Cookies и User-Agent с API-ключом больше не понадобятся.\n"
        f"• Старый вход по cookies Playerok поддерживает только до <b>{cutoff}</b>."
    )


def seal_onboarding_prompt() -> str:
    """Текст стартового приглашения подключить Playerok в Seal."""
    cutoff = COOKIE_DEPRECATION_DATE.strftime("%d.%m.%Y")
    return (
        "🦭 <b>Playerok пока не подключён</b>\n\n"
        "🔑 <b>Быстрый и стабильный вход — по API-ключу:</b>\n"
        "Выпустите бессрочный ключ на <a href=\"https://playerok.com/api-keys\">playerok.com/api-keys</a> "
        "и нажмите «🔑 Войти по API-ключу» — cookies и User-Agent настраивать не придётся.\n\n"
        f"🍪 Запасной вариант — вход по cookies (работает на Playerok до <b>{cutoff}</b>)."
    )
