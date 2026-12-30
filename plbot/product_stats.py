"""
Статистика по товарам: база всех проданных товаров.

Товар — группа продаж с одинаковым названием. Смайлики и значки, регистр, лишние
пробелы, «ё»/«е» и «красивые» буквы (𝐆𝐓𝐀) при сравнении не учитываются; группа
показывается под названием, которое попалось первым.

Для каждого товара хранятся продажи и выручка, продажи по дням (лучшие дни и
график), часы и дни недели покупок, покупатели, возвраты и оценки из отзывов.
Отдельно — траты бота на поднятия/восстановления по названию лота.

Одна сделка не учитывается дважды: id учтённых сделок запоминаются.

После обновления или установки (файла базы ещё нет) бот один раз загружает
последние HISTORY_LIMIT продаж с Playerok — см. run_history_import. Если бот
перезапустить посреди загрузки, она продолжится с той же страницы.

Все даты — московское время.
"""
import atexit
import json
import logging
import os
import threading
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable

import paths

from .stats import MSK_TZ, _pack, _point, msk_now, series_by_days


PRODUCT_STATS_FILE = paths.PRODUCT_STATS_FILE
logger = logging.getLogger("seal.product_stats")

# Сколько товаров в базе. Когда база полная, новый товар вытесняет тот,
# который дольше всех не продавался.
MAX_PRODUCTS = 500
# Покупателей на товар: вытесняется купивший меньше всех и давнее всех.
MAX_BUYERS_PER_PRODUCT = 50
# Сколько id сделок помнить для защиты от повторного учёта.
MAX_TRACKED_DEALS = 2000
# Траты на поднятия: сколько разных названий лотов помнить.
MAX_RAISE_KEYS = 500
# Продажи и поднятия товара: последние DAY_DETAIL_DAYS дней — по дням, старше —
# по неделям (так база в разы меньше), всё старше DAY_RETENTION_DAYS удаляется.
DAY_RETENTION_DAYS = 400
DAY_DETAIL_DAYS = 60
# Записи на диск объединяются: сохранение не чаще раза в SAVE_DELAY_SECONDS.
SAVE_DELAY_SECONDS = 3.0
# С какого числа продаж показывать «когда покупают».
MIN_SALES_FOR_TIMES = 5

# Загрузка истории продаж с Playerok
HISTORY_LIMIT = 300
HISTORY_PAGE_SIZE = 24
HISTORY_PAUSE_SECONDS = 5
HISTORY_MAX_PAGES = 60
HISTORY_RETRY_DELAYS = (5, 10, 20, 40, 60, 60)

HISTORY_PENDING = "pending"
HISTORY_RUNNING = "running"
HISTORY_DONE = "done"
HISTORY_ERROR = "error"

FLAG_SALE = 1
FLAG_REFUND = 2
FLAG_REVIEW = 4

SORTS = ("count", "sum", "last")
SORT_NAMES = {
    "count": "по количеству",
    "sum": "по выручке",
    "last": "по последней продаже",
}

WEEKDAY_NAMES = ("пн", "вт", "ср", "чт", "пт", "сб", "вс")

_lock = threading.RLock()
_data: dict[str, Any] | None = None
_by_key: dict[str, str] = {}
_last_prune_day: str | None = None
_dirty = False
_save_timer: threading.Timer | None = None

_thread_lock = threading.Lock()
_import_thread: threading.Thread | None = None


# ---------------------------------------------------------------------------
# Названия
# ---------------------------------------------------------------------------

# Смайлики, значки (★ ✅ ™), модификаторы, невидимые символы и вариации эмодзи
_DROP_CATEGORIES = frozenset({"So", "Sk", "Cf", "Co", "Cs", "Cn", "Mn", "Me"})


def _drop_symbols(text: str) -> str:
    return "".join(" " if unicodedata.category(ch) in _DROP_CATEGORIES else ch for ch in text)


def normalize_name(name: Any) -> str:
    """
    Ключ группы товара: без смайликов и значков, без регистра, «ё» = «е»,
    «красивые» буквы приведены к обычным, пробелы схлопнуты.
    Знаки препинания и цифры не трогаются.
    """
    raw = str(name or "")
    # Значки убираем до NFKC: иначе «™» превратится в буквы «TM».
    text = unicodedata.normalize("NFKC", _drop_symbols(raw))
    text = _drop_symbols(text).casefold().replace("ё", "е")
    key = " ".join(text.split())
    if key:
        return key
    return " ".join(raw.casefold().split())


# ---------------------------------------------------------------------------
# Хранилище
# ---------------------------------------------------------------------------

def _money(value: Any) -> float:
    try:
        return round(float(value), 2)
    except Exception:
        return 0.0


def _int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _ts(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%S")


def _parse_ts(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))
    except ValueError:
        return None


def _empty_history(status: str = HISTORY_PENDING) -> dict[str, Any]:
    return {
        "status": status,
        "cursor": None,
        "pages": 0,
        "seen": 0,
        "added": 0,
        "started_at": None,
        "finished_at": None,
        "oldest_at": None,
        "newest_at": None,
        "last_error": None,
    }


def _empty_data(status: str = HISTORY_PENDING) -> dict[str, Any]:
    return {
        "version": 1,
        "next_id": 1,
        "products": {},
        # ключ названия -> {count, sum, last_at, days: {"YYYY-MM-DD": [кол-во, сумма]}}
        "raises": {},
        # С какого момента траты на поднятия пишутся по товарам
        "raises_since": _ts(msk_now()),
        "deals": {},
        "history": _empty_history(status),
    }


def _new_product(pid: int, key: str, name: str) -> dict[str, Any]:
    return {
        "id": pid,
        "key": key,
        "name": name,
        "count": 0,
        "sum": 0.0,
        "refund_count": 0,
        "refund_sum": 0.0,
        "premium_sum": 0.0,
        "first_at": None,
        "last_at": None,
        "price_min": None,
        "price_max": None,
        # "YYYY-MM-DD" -> [кол-во, сумма] за последние DAY_DETAIL_DAYS дней
        "days": {},
        # понедельник "YYYY-MM-DD" -> [кол-во, сумма] для более старых недель
        "weeks": {},
        # Расходы на Премиум (item.priorityPrice) по дням/неделям: "YYYY-MM-DD" -> [кол-во, сумма]
        "premium_days": {},
        "premium_weeks": {},
        "best_count": None,
        "best_sum": None,
        "hours": [0] * 24,
        "weekdays": [0] * 7,
        # ник -> [покупок, сумма, последняя покупка]
        "buyers": {},
        "buyers_capped": False,
        "rating_sum": 0,
        "rating_count": 0,
    }


def _clean_days(raw: Any) -> dict[str, list]:
    cutoff = (msk_now().date() - timedelta(days=DAY_RETENTION_DAYS)).isoformat()
    result = {}
    for key, value in (raw.items() if isinstance(raw, dict) else []):
        if isinstance(key, str) and key >= cutoff and isinstance(value, (list, tuple)) and len(value) >= 2:
            result[key] = [max(0, _int(value[0])), _money(value[1])]
    return result


def _normalize_product(raw: Any, pid: str) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()
    if not name:
        return None
    product = _new_product(_int(raw.get("id"), _int(pid)), str(raw.get("key") or normalize_name(name)), name)
    product["count"] = max(0, _int(raw.get("count")))
    product["sum"] = _money(raw.get("sum"))
    product["refund_count"] = max(0, _int(raw.get("refund_count")))
    product["refund_sum"] = _money(raw.get("refund_sum"))
    product["premium_sum"] = _money(raw.get("premium_sum"))
    for field in ("first_at", "last_at"):
        product[field] = raw.get(field) if _parse_ts(raw.get(field)) else None
    for field in ("price_min", "price_max"):
        product[field] = _money(raw[field]) if raw.get(field) is not None else None

    product["days"] = _clean_days(raw.get("days"))
    product["weeks"] = _clean_days(raw.get("weeks"))
    product["premium_days"] = _clean_days(raw.get("premium_days"))
    product["premium_weeks"] = _clean_days(raw.get("premium_weeks"))

    best_count = raw.get("best_count")
    if isinstance(best_count, dict) and best_count.get("date"):
        product["best_count"] = {"date": str(best_count["date"]), "count": _int(best_count.get("count"))}
    best_sum = raw.get("best_sum")
    if isinstance(best_sum, dict) and best_sum.get("date"):
        product["best_sum"] = {"date": str(best_sum["date"]), "sum": _money(best_sum.get("sum"))}

    for field, size in (("hours", 24), ("weekdays", 7)):
        values = raw.get(field)
        if isinstance(values, list) and len(values) == size:
            product[field] = [max(0, _int(v)) for v in values]

    buyers = raw.get("buyers") if isinstance(raw.get("buyers"), dict) else {}
    for nick, value in buyers.items():
        if isinstance(value, (list, tuple)) and len(value) >= 3:
            product["buyers"][str(nick)] = [max(0, _int(value[0])), _money(value[1]), str(value[2] or "")]
    product["buyers_capped"] = bool(raw.get("buyers_capped"))
    product["rating_sum"] = max(0, _int(raw.get("rating_sum")))
    product["rating_count"] = max(0, _int(raw.get("rating_count")))
    return product


def _normalize_data(raw: Any) -> dict[str, Any]:
    data = _empty_data(HISTORY_DONE)
    if not isinstance(raw, dict):
        return data
    products = raw.get("products") if isinstance(raw.get("products"), dict) else {}
    max_id = 0
    for pid, value in products.items():
        product = _normalize_product(value, pid)
        if product is None:
            continue
        data["products"][str(product["id"])] = product
        max_id = max(max_id, product["id"])
    data["next_id"] = max(_int(raw.get("next_id"), 1), max_id + 1)

    raises = raw.get("raises") if isinstance(raw.get("raises"), dict) else {}
    for key, value in raises.items():
        if isinstance(value, dict):
            data["raises"][str(key)] = {
                "count": max(0, _int(value.get("count"))),
                "sum": _money(value.get("sum")),
                "last_at": str(value.get("last_at") or ""),
                "days": _clean_days(value.get("days")),
                "weeks": _clean_days(value.get("weeks")),
            }
    # В базах без этого поля (до записи поднятий по дням) — считаем с момента загрузки
    data["raises_since"] = raw.get("raises_since") if _parse_ts(raw.get("raises_since")) else _ts(msk_now())

    deals = raw.get("deals") if isinstance(raw.get("deals"), dict) else {}
    for deal_id, flags in list(deals.items())[-MAX_TRACKED_DEALS:]:
        data["deals"][str(deal_id)] = _int(flags)

    history = raw.get("history") if isinstance(raw.get("history"), dict) else {}
    merged = _empty_history(HISTORY_DONE)
    for key in merged:
        if key in history:
            merged[key] = history[key]
    if merged["status"] not in (HISTORY_PENDING, HISTORY_RUNNING, HISTORY_DONE, HISTORY_ERROR):
        merged["status"] = HISTORY_DONE
    for key in ("pages", "seen", "added"):
        merged[key] = max(0, _int(merged[key]))
    data["history"] = merged
    return data


def _rebuild_index():
    _by_key.clear()
    for pid, product in (_data or {}).get("products", {}).items():
        _by_key[product["key"]] = pid


def _ensure_loaded() -> dict[str, Any]:
    global _data
    if _data is not None:
        return _data
    if os.path.exists(PRODUCT_STATS_FILE):
        try:
            with open(PRODUCT_STATS_FILE, "r", encoding="utf-8") as f:
                _data = _normalize_data(json.load(f))
        except Exception as e:
            logger.error("Не удалось прочитать базу товаров: %s — начинаю новую", e)
            try:
                os.replace(PRODUCT_STATS_FILE, PRODUCT_STATS_FILE + ".broken")
            except OSError:
                pass
            _data = _empty_data(HISTORY_PENDING)
    else:
        # Базы ещё нет — первый запуск после обновления или установки:
        # загрузим последние продажи с Playerok.
        _data = _empty_data(HISTORY_PENDING)
    _rebuild_index()
    return _data


def _monday(key: str) -> str:
    day = date.fromisoformat(key)
    return (day - timedelta(days=day.weekday())).isoformat()


def _prune_days(data: dict[str, Any]):
    """
    Раз в день: дни старше DAY_DETAIL_DAYS сворачиваются в недели,
    недели старше DAY_RETENTION_DAYS удаляются.
    """
    global _last_prune_day
    today = msk_now().date()
    if _last_prune_day == today.isoformat():
        return
    _last_prune_day = today.isoformat()
    detail_cutoff = (today - timedelta(days=DAY_DETAIL_DAYS)).isoformat()
    cutoff = (today - timedelta(days=DAY_RETENTION_DAYS)).isoformat()
    for holder in list(data["products"].values()) + list(data["raises"].values()):
        for d_field, w_field in (("days", "weeks"), ("premium_days", "premium_weeks")):
            if d_field == "premium_days" and d_field not in holder:
                continue
            days = holder.setdefault(d_field, {})
            weeks = holder.setdefault(w_field, {})
            for key in [k for k in days if k < detail_cutoff]:
                count, total = days.pop(key)
                week = weeks.setdefault(_monday(key), [0, 0.0])
                week[0] += count
                week[1] = round(week[1] + total, 2)
            for key in [k for k in weeks if k < cutoff]:
                weeks.pop(key, None)


def _save():
    try:
        _prune_days(_data)
        os.makedirs(os.path.dirname(PRODUCT_STATS_FILE), exist_ok=True)
        tmp_path = f"{PRODUCT_STATS_FILE}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(_data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, PRODUCT_STATS_FILE)
    except Exception as e:
        logger.error("Ошибка при сохранении базы товаров: %s", e)


def _request_save():
    """Сохранить чуть позже: несколько записей подряд (поднятия пачкой) — одно сохранение."""
    global _dirty, _save_timer
    _dirty = True
    if _save_timer is None or not _save_timer.is_alive():
        _save_timer = threading.Timer(SAVE_DELAY_SECONDS, flush)
        _save_timer.daemon = True
        _save_timer.start()


def flush():
    """Записывает отложенные изменения на диск (и при выходе из бота)."""
    global _dirty
    with _lock:
        if not _dirty or _data is None:
            return
        _dirty = False
        _save()


atexit.register(flush)


def load():
    """Загружает базу с диска (при старте бота)."""
    global _data
    with _lock:
        flush()
        _data = None
        _ensure_loaded()


def _reset(data: dict[str, Any] | None = None):
    """Для тестов: забыть загруженную базу."""
    global _data, _dirty
    with _lock:
        _dirty = False
        _data = data
        _rebuild_index()


# ---------------------------------------------------------------------------
# Запись
# ---------------------------------------------------------------------------

def _mark_deal(data: dict[str, Any], deal_id: Any, flag: int) -> bool:
    """Отмечает событие сделки. False — это событие по этой сделке уже учтено."""
    deal_id = str(deal_id or "").strip()
    if not deal_id:
        return True
    deals = data["deals"]
    flags = _int(deals.get(deal_id))
    if flags & flag:
        return False
    if deal_id in deals:
        deals[deal_id] = flags | flag
    else:
        deals[deal_id] = flag
        while len(deals) > MAX_TRACKED_DEALS:
            deals.pop(next(iter(deals)))
    return True


def _product_by_key(data: dict[str, Any], key: str) -> dict[str, Any] | None:
    pid = _by_key.get(key)
    return data["products"].get(pid) if pid is not None else None


def _evict_product(data: dict[str, Any]):
    products = data["products"]
    pid = min(products, key=lambda p: (products[p].get("last_at") or "", products[p]["count"]))
    victim = products.pop(pid)
    _by_key.pop(victim["key"], None)
    logger.info("База товаров заполнена (%s) — убран дольше всех не продававшийся «%s»",
                MAX_PRODUCTS, victim["name"])


def _get_or_create(data: dict[str, Any], key: str, name: str) -> dict[str, Any]:
    product = _product_by_key(data, key)
    if product is not None:
        return product
    if len(data["products"]) >= MAX_PRODUCTS:
        _evict_product(data)
    pid = int(data["next_id"])
    data["next_id"] = pid + 1
    product = _new_product(pid, key, name)
    data["products"][str(pid)] = product
    _by_key[key] = str(pid)
    return product


def _apply_sale(
    data: dict[str, Any],
    name: str,
    amount: float,
    buyer: str | None,
    when: datetime,
    premium_cost: float = 0.0,
):
    product = _get_or_create(data, normalize_name(name), name)
    ts = _ts(when)
    prem = max(0.0, _money(premium_cost))
    product["count"] += 1
    product["sum"] = round(product["sum"] + amount, 2)
    if prem > 0:
        product["premium_sum"] = round(float(product.get("premium_sum", 0.0) or 0.0) + prem, 2)
    if product["first_at"] is None or ts < product["first_at"]:
        product["first_at"] = ts
    if product["last_at"] is None or ts > product["last_at"]:
        product["last_at"] = ts
    if amount > 0:
        if product["price_min"] is None or amount < product["price_min"]:
            product["price_min"] = amount
        if product["price_max"] is None or amount > product["price_max"]:
            product["price_max"] = amount

    day_key = when.date().isoformat()
    # старые дни (например, из загруженной истории) свернутся в недели при ежедневной очистке
    day = product["days"].setdefault(day_key, [0, 0.0])
    day[0] += 1
    day[1] = round(day[1] + amount, 2)
    if prem > 0:
        pday = product.setdefault("premium_days", {}).setdefault(day_key, [0, 0.0])
        pday[0] += 1
        pday[1] = round(pday[1] + prem, 2)
    best_count = product["best_count"]
    if best_count is None or day[0] > best_count["count"]:
        product["best_count"] = {"date": day_key, "count": day[0]}
    best_sum = product["best_sum"]
    if day[1] > 0 and (best_sum is None or day[1] > best_sum["sum"]):
        product["best_sum"] = {"date": day_key, "sum": day[1]}

    product["hours"][when.hour] += 1
    product["weekdays"][when.weekday()] += 1

    buyer = str(buyer or "").strip()
    if buyer:
        buyers = product["buyers"]
        entry = buyers.get(buyer)
        if entry is None:
            if len(buyers) >= MAX_BUYERS_PER_PRODUCT:
                victim = min(buyers, key=lambda b: (buyers[b][0], buyers[b][2]))
                buyers.pop(victim)
                product["buyers_capped"] = True
            buyers[buyer] = [1, amount, ts]
        else:
            entry[0] += 1
            entry[1] = round(entry[1] + amount, 2)
            if ts > entry[2]:
                entry[2] = ts
    return product


def _apply_refund(data: dict[str, Any], name: str, amount: float) -> bool:
    product = _product_by_key(data, normalize_name(name))
    if product is None:
        return False
    product["refund_count"] += 1
    product["refund_sum"] = round(product["refund_sum"] + amount, 2)
    return True


def _apply_rating(data: dict[str, Any], name: str, rating: Any) -> bool:
    rating = _int(rating)
    if not 1 <= rating <= 5:
        return False
    product = _product_by_key(data, normalize_name(name))
    if product is None:
        return False
    product["rating_sum"] += rating
    product["rating_count"] += 1
    return True


def record_sale(
    deal_id: Any,
    name: Any,
    amount: Any,
    buyer: Any = None,
    when: datetime | None = None,
    premium_cost: Any = 0.0,
) -> bool:
    """Новая продажа. False — название пустое или эта сделка уже учтена."""
    name = str(name or "").strip()
    if not name:
        return False
    with _lock:
        data = _ensure_loaded()
        if not _mark_deal(data, deal_id, FLAG_SALE):
            return False
        _apply_sale(
            data, name, _money(amount), str(buyer or "") or None, when or msk_now(),
            premium_cost=_money(premium_cost),
        )
        _request_save()
        return True


def record_refund(deal_id: Any, name: Any, amount: Any) -> bool:
    """Возврат по сделке. Учитывается, если товар есть в базе, и только один раз."""
    name = str(name or "").strip()
    if not name:
        return False
    with _lock:
        data = _ensure_loaded()
        if _product_by_key(data, normalize_name(name)) is None:
            return False
        if not _mark_deal(data, deal_id, FLAG_REFUND):
            return False
        _apply_refund(data, name, _money(amount))
        _request_save()
        return True


def record_review(deal_id: Any, name: Any, rating: Any) -> bool:
    """Оценка из отзыва. Учитывается, если товар есть в базе, и только один раз."""
    name = str(name or "").strip()
    if not name or not 1 <= _int(rating) <= 5:
        return False
    with _lock:
        data = _ensure_loaded()
        if _product_by_key(data, normalize_name(name)) is None:
            return False
        if not _mark_deal(data, deal_id, FLAG_REVIEW):
            return False
        _apply_rating(data, name, rating)
        _request_save()
        return True


def record_raise(name: Any, amount: Any) -> bool:
    """Бот заплатил за поднятие/восстановление лота с этим названием."""
    name = str(name or "").strip()
    if not name:
        return False
    with _lock:
        data = _ensure_loaded()
        key = normalize_name(name)
        raises = data["raises"]
        entry = raises.get(key)
        if entry is None:
            if len(raises) >= MAX_RAISE_KEYS:
                raises.pop(min(raises, key=lambda k: raises[k].get("last_at") or ""))
            entry = raises[key] = {"count": 0, "sum": 0.0, "last_at": "", "days": {}}
        now = msk_now()
        value = _money(amount)
        entry["count"] += 1
        entry["sum"] = round(entry["sum"] + value, 2)
        entry["last_at"] = _ts(now)
        day = entry.setdefault("days", {}).setdefault(now.date().isoformat(), [0, 0.0])
        day[0] += 1
        day[1] = round(day[1] + value, 2)
        _request_save()
        return True


def raises_since() -> datetime | None:
    """С какого момента траты на поднятия записываются по товарам."""
    with _lock:
        return _parse_ts(_ensure_loaded().get("raises_since"))


# ---------------------------------------------------------------------------
# Чтение
# ---------------------------------------------------------------------------

def products_count() -> int:
    with _lock:
        return len(_ensure_loaded()["products"])


def list_products(sort: str = "count", query: str = "") -> list[dict[str, Any]]:
    """
    Товары для списка: id, name, count, sum, last_at.
    query — полное название или слова в любом порядке (часть слова тоже подходит).
    """
    if sort not in SORTS:
        sort = "count"
    tokens = normalize_name(query).split() if str(query or "").strip() else []
    with _lock:
        rows = [
            {"id": p["id"], "name": p["name"], "count": p["count"], "sum": p["sum"],
             "last_at": p["last_at"] or ""}
            for p in _ensure_loaded()["products"].values()
            if all(token in p["key"] for token in tokens)
        ]
    if sort == "sum":
        rows.sort(key=lambda r: (-r["sum"], -r["count"], r["name"].casefold()))
    elif sort == "last":
        rows.sort(key=lambda r: r["last_at"], reverse=True)
    else:
        rows.sort(key=lambda r: (-r["count"], -r["sum"], r["name"].casefold()))
    return rows


def _find(pid: Any) -> dict[str, Any] | None:
    return _ensure_loaded()["products"].get(str(_int(pid, -1)))


def product_summary(pid: Any) -> dict[str, Any] | None:
    """Всё для карточки товара, уже посчитанное."""
    with _lock:
        product = _find(pid)
        if product is None:
            return None
        raise_entry = _ensure_loaded()["raises"].get(product["key"]) or {}
        p = json.loads(json.dumps(product))

    count = p["count"]
    summary: dict[str, Any] = {
        "id": p["id"],
        "name": p["name"],
        "count": count,
        "sum": p["sum"],
        "avg": round(p["sum"] / count, 2) if count else 0.0,
        "refund_count": p["refund_count"],
        "refund_sum": p["refund_sum"],
        "refund_pct": round(p["refund_count"] * 100 / count, 1) if count else 0.0,
        "first_at": _parse_ts(p["first_at"]),
        "last_at": _parse_ts(p["last_at"]),
        "price_min": p["price_min"],
        "price_max": p["price_max"],
        "best_count": p["best_count"],
        "best_sum": p["best_sum"],
        "rating_avg": round(p["rating_sum"] / p["rating_count"], 2) if p["rating_count"] else None,
        "rating_count": p["rating_count"],
        "raise_count": _int(raise_entry.get("count")),
        "raise_sum": _money(raise_entry.get("sum")),
        "premium_sum": _money(p.get("premium_sum", 0.0)),
        "raises_since": raises_since(),
    }
    summary["net"] = round(
        p["sum"] - p["refund_sum"] - summary["premium_sum"] - summary["raise_sum"], 2
    )
    last_at = summary["last_at"]
    summary["days_since_last"] = (msk_now().date() - last_at.date()).days if last_at else None

    summary["times_enough"] = count >= MIN_SALES_FOR_TIMES
    hours = sorted((n, h) for h, n in enumerate(p["hours"]) if n > 0)
    summary["top_hours"] = [(h, n) for n, h in sorted(hours, key=lambda x: (-x[0], x[1]))[:3]]
    weekdays = [(d, n) for d, n in enumerate(p["weekdays"]) if n > 0]
    summary["top_weekdays"] = sorted(weekdays, key=lambda x: (-x[1], x[0]))[:2]

    buyers = p["buyers"]
    top = None
    if buyers:
        nick, (b_count, b_sum, _) = max(buyers.items(), key=lambda kv: (kv[1][0], kv[1][1], kv[1][2]))
        top = {"name": nick, "count": b_count, "sum": b_sum}
    summary["top_buyer"] = top
    summary["buyers_total"] = len(buyers)
    summary["buyers_capped"] = p["buyers_capped"]
    summary["repeat_buyers"] = sum(1 for value in buyers.values() if value[0] >= 2)
    return summary


PRODUCT_PERIODS = ("7d", "30d", "all")


def product_chart_series(pid: Any, period: str = "30d") -> dict[str, Any] | None:
    """
    Точки графика товара: продажи, выручка, траты на поднятия и «чистыми»
    (выручка минус расходы на Премиум и поднятия).
    - 7d / 30d — последние 7 или 30 дней по дням;
    - all — с первой продажи: по дням, если это не больше CHART_MAX_DAILY_POINTS дней
      и нет свёрнутых недель, иначе по неделям.
    Поднятия и «чистыми» до начала их записи по товарам — None («нет данных»).
    """
    from .stats import CHART_MAX_DAILY_POINTS

    with _lock:
        product = _find(pid)
        if product is None:
            return None
        data = _ensure_loaded()
        raise_entry = data["raises"].get(product["key"]) or {}
        sale_days, sale_weeks = dict(product["days"]), dict(product.get("weeks") or {})
        prem_days = dict(product.get("premium_days") or {})
        prem_weeks = dict(product.get("premium_weeks") or {})
        raise_days, raise_weeks = dict(raise_entry.get("days") or {}), dict(raise_entry.get("weeks") or {})
        name = product["name"]
        since = _parse_ts(data.get("raises_since"))
    raises_from = since.date() if since else None
    today = msk_now().date()

    def values(key: str) -> dict:
        sale = sale_days.get(key) or [0, 0.0]
        prem = prem_days.get(key) or [0, 0.0]
        raise_ = raise_days.get(key) or [0, 0.0]
        return {"count": sale[0], "sum": sale[1], "premium": prem[1], "raises": raise_[1]}

    if period == "all":
        starts = [min(d) for d in (sale_days, raise_days, prem_days, sale_weeks, raise_weeks, prem_weeks) if d]
        try:
            first = date.fromisoformat(min(starts)) if starts else today
        except ValueError:
            first = today
        span = (today - first).days + 1
        if not sale_weeks and not raise_weeks and not prem_weeks and span <= CHART_MAX_DAILY_POINTS:
            keys = [(first + timedelta(days=i)).isoformat() for i in range(span)]
            series = series_by_days({k: values(k) for k in keys}, keys, raises_from=raises_from)
        else:
            labels, points = [], []
            week = first - timedelta(days=first.weekday())
            while week <= today:
                key = week.isoformat()
                count = (sale_weeks.get(key) or [0, 0.0])[0]
                total = (sale_weeks.get(key) or [0, 0.0])[1]
                premium = (prem_weeks.get(key) or [0, 0.0])[1]
                raises = (raise_weeks.get(key) or [0, 0.0])[1]
                for i in range(7):
                    v = values((week + timedelta(days=i)).isoformat())
                    count += v["count"]
                    total += v["sum"]
                    premium += v["premium"]
                    raises += v["raises"]
                known = raises_from is None or week + timedelta(days=6) >= raises_from
                labels.append(week.strftime("%d.%m"))
                points.append(_point(
                    {"count": count, "sum": total, "premium": premium, "raises": raises},
                    raises_known=known,
                ))
                week += timedelta(days=7)
            series = _pack(labels, points, "week", first.isoformat(), today.isoformat())
    else:
        days = 7 if period == "7d" else 30
        keys = [(today - timedelta(days=days - 1 - i)).isoformat() for i in range(days)]
        series = series_by_days({k: values(k) for k in keys}, keys, raises_from=raises_from)
    series["name"] = name
    series["raises_since"] = since
    return series


# ---------------------------------------------------------------------------
# История продаж с Playerok
# ---------------------------------------------------------------------------

def history_state() -> dict[str, Any]:
    with _lock:
        return dict(_ensure_loaded()["history"])


def history_needs_run() -> bool:
    """Загрузка ещё не закончена: не начиналась, прервана перезапуском или остановилась на ошибке."""
    return history_state()["status"] in (HISTORY_PENDING, HISTORY_RUNNING, HISTORY_ERROR)


def history_import_running() -> bool:
    with _thread_lock:
        return _import_thread is not None and _import_thread.is_alive()


def reset_history_for_reimport() -> bool:
    """
    Сбрасывает импортированную базу продаж товаров для пересчёта с учётом реальной комиссии Playerok и Премиума.
    Траты на поднятия (`raises`, `raises_since`) сохраняются без изменений.
    """
    if history_import_running():
        return False
    with _lock:
        data = _ensure_loaded()
        data["products"] = {}
        data["deals"] = {}
        data["next_id"] = 1
        data["history"] = _empty_history(HISTORY_PENDING)
        _rebuild_index()
        _save()
        return True


def _iso_to_msk(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(MSK_TZ).replace(tzinfo=None)


def deal_to_sale(
    deal: Any,
    account_id: Any = None,
    tx_by_deal: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """
    Продажа из сделки Playerok. None — это покупка самого аккаунта.
    Сумма — чистая выручка продавца после комиссии Playerok:
    deal.transaction.value -> SELL-транзакция по dealId -> fee_multiplier -> оценка комиссии.
    Также извлекает расход на Премиум-статус товара (`item.priorityPrice`).
    """
    from .deal_revenue import extract_deal_premium_cost, resolve_deal_revenue

    user = getattr(deal, "user", None)
    buyer_id = getattr(user, "id", None)
    if account_id is not None and buyer_id is not None and str(buyer_id) == str(account_id):
        return None
    item = getattr(deal, "item", None)
    deal_id = str(getattr(deal, "id", "") or "")
    amount, _source = resolve_deal_revenue(deal, tx_by_deal=tx_by_deal)
    premium_cost = extract_deal_premium_cost(deal)
    created_raw = getattr(deal, "created_at", None)
    if not created_raw and deal_id and tx_by_deal and deal_id in tx_by_deal:
        tx_entry = tx_by_deal[deal_id]
        if isinstance(tx_entry, dict):
            created_raw = tx_entry.get("created_at")
    review = getattr(deal, "review", None)
    status = getattr(getattr(deal, "status", None), "name", None) or str(getattr(deal, "status", "") or "")
    return {
        "id": deal_id,
        "name": str(getattr(item, "name", "") or "").strip(),
        "amount": _money(amount),
        "premium": _money(premium_cost),
        "buyer": str(getattr(user, "username", "") or "") or None,
        "when": _iso_to_msk(created_raw) or msk_now(),
        "refunded": status == "ROLLED_BACK",
        "rating": getattr(review, "rating", None) if review is not None else None,
    }


def apply_history_page(
    deals: list[Any],
    end_cursor: Any,
    has_next: bool,
    account_id: Any = None,
    tx_by_deal: dict[str, dict[str, Any]] | None = None,
) -> bool:
    """
    Учитывает одну страницу сделок и запоминает, откуда продолжать.
    Возвращает True, когда загрузка закончена.
    """
    with _lock:
        data = _ensure_loaded()
        history = data["history"]
        done = False
        for deal in deals or []:
            if history["seen"] >= HISTORY_LIMIT:
                done = True
                break
            sale = deal_to_sale(deal, account_id, tx_by_deal=tx_by_deal)
            if sale is None:
                continue
            history["seen"] += 1
            ts = _ts(sale["when"])
            if history["oldest_at"] is None or ts < history["oldest_at"]:
                history["oldest_at"] = ts
            if history["newest_at"] is None or ts > history["newest_at"]:
                history["newest_at"] = ts
            if not sale["name"]:
                continue
            if _mark_deal(data, sale["id"], FLAG_SALE):
                _apply_sale(
                    data, sale["name"], sale["amount"], sale["buyer"], sale["when"],
                    premium_cost=sale.get("premium", 0.0),
                )
                history["added"] += 1
            if sale["refunded"] and _mark_deal(data, sale["id"], FLAG_REFUND):
                _apply_refund(data, sale["name"], sale["amount"])
            if sale["rating"] is not None and _mark_deal(data, sale["id"], FLAG_REVIEW):
                _apply_rating(data, sale["name"], sale["rating"])

        history["pages"] += 1
        cursor = str(end_cursor) if end_cursor else None
        if (
            history["seen"] >= HISTORY_LIMIT
            or not has_next
            or not cursor
            or cursor == history["cursor"]
            or history["pages"] >= HISTORY_MAX_PAGES
        ):
            done = True
        history["cursor"] = cursor
        if done:
            history["status"] = HISTORY_DONE
            history["finished_at"] = _ts(msk_now())
            history["last_error"] = None
        _save()
        return done


def _short_error(error: Exception) -> str:
    text = " ".join(str(error).split()) or error.__class__.__name__
    return text[:300]


def _wait(stop_event: threading.Event | None, seconds: float, sleep: Callable[[float], Any] | None) -> bool:
    """Пауза. True — пора остановиться."""
    if sleep is None and stop_event is not None:
        return stop_event.wait(seconds)
    (sleep or time.sleep)(seconds)
    return bool(stop_event is not None and stop_event.is_set())


def _fmt_period(history: dict[str, Any]) -> str:
    oldest = _parse_ts(history.get("oldest_at"))
    newest = _parse_ts(history.get("newest_at"))
    if not oldest or not newest:
        return "—"
    return f"{oldest:%d.%m.%Y} — {newest:%d.%m.%Y}"


def _resolve_account(account: Any) -> Any:
    """Аккаунт или функция, которая возвращает текущий аккаунт (после переподключения он новый)."""
    if callable(account) and not hasattr(account, "get_deals"):
        return account()
    return account


def _enrich_missing_deals(
    current: Any,
    deals: list[Any],
    account_id: Any,
    tx_by_deal: dict[str, dict[str, Any]],
    stop_event: threading.Event | None,
    sleep: Callable[[float], Any] | None,
    log: logging.Logger,
) -> list[Any]:
    """
    Для исходящих продаж, у которых отсутствует точная сумма после комиссии или ``item.priorityPrice``,
    аккуратно добирает полную сделку через ``get_deal``, чтобы получить точный ``transaction.value``,
    ``item.priorityPrice`` и ``created_at``.
    """
    if current is None or not hasattr(current, "get_deal"):
        return deals

    enriched: list[Any] = []
    fetched = 0
    for deal in deals:
        user = getattr(deal, "user", None)
        buyer_id = getattr(user, "id", None)
        is_purchase = account_id is not None and buyer_id is not None and str(buyer_id) == str(account_id)
        deal_id = str(getattr(deal, "id", "") or "").strip()
        has_tx = getattr(getattr(deal, "transaction", None), "value", None) is not None
        in_map = bool(deal_id and deal_id in tx_by_deal)
        item_obj = getattr(deal, "item", None)
        prio = getattr(item_obj, "priority", None)
        prio_is_default = (getattr(prio, "name", str(prio) if prio is not None else "").upper() == "DEFAULT")
        has_priority_price = (getattr(item_obj, "priority_price", None) is not None) or prio_is_default
        needs_fetch = (not has_tx and not in_map) or not has_priority_price
        if not is_purchase and deal_id and needs_fetch:
            if stop_event is not None and stop_event.is_set():
                enriched.append(deal)
                continue
            try:
                full = current.get_deal(deal_id)
                if full is not None:
                    deal = full
                    fetched += 1
                    if fetched % 4 == 0:
                        _wait(stop_event, 0.25, sleep)
            except Exception as e:
                log.debug("История продаж: не удалось добрать сделку %s для комиссии/Премиума: %s", deal_id, e)
        enriched.append(deal)
    return enriched


def run_history_import(account: Any, stop_event: threading.Event | None = None,
                       sleep: Callable[[float], Any] | None = None,
                       log: logging.Logger | None = None) -> str:
    """
    Загружает последние HISTORY_LIMIT продаж: по HISTORY_PAGE_SIZE сделок за запрос,
    после удачного запроса пауза HISTORY_PAUSE_SECONDS. При ошибке — повторы с
    паузами HISTORY_RETRY_DELAYS; если не помогло, загрузка останавливается и
    продолжится с той же страницы при следующем запуске. Возвращает итоговый статус.
    account — аккаунт Playerok или функция, возвращающая текущий аккаунт.
    """
    from .deal_revenue import fetch_sell_transactions_map

    log = log or logger
    with _lock:
        data = _ensure_loaded()
        history = data["history"]
        if history["status"] == HISTORY_DONE:
            return HISTORY_DONE
        resumed = history["pages"] > 0
        history["status"] = HISTORY_RUNNING
        history["last_error"] = None
        if not history["started_at"]:
            history["started_at"] = _ts(msk_now())
        _save()
        seen, pages = history["seen"], history["pages"]
    if resumed:
        log.info(f"📥 Продолжаю загрузку истории продаж для статистики по товарам: "
                 f"просмотрено {seen} из {HISTORY_LIMIT}, страниц {pages}")
    else:
        log.info(f"📥 Загружаю историю продаж для статистики по товарам: последние {HISTORY_LIMIT} продаж, "
                 f"по {HISTORY_PAGE_SIZE} сделки за запрос, пауза {HISTORY_PAUSE_SECONDS} с")

    # Заранее подгружаем SELL-транзакции (24 за запрос) — в них лежат точные суммы после комиссии Playerok и даты
    tx_by_deal: dict[str, dict[str, Any]] = {}
    initial_account = _resolve_account(account)
    if initial_account is not None:
        tx_by_deal = fetch_sell_transactions_map(
            initial_account,
            max_deals=HISTORY_LIMIT + 50,
            max_pages=20,
            pause_seconds=0.8 if sleep is None else 0.0,
            stop_event=stop_event,
            sleep=sleep,
            log=log,
        )
        if tx_by_deal:
            log.info(f"📥 Для учёта комиссии Playerok загружено {len(tx_by_deal)} SELL-транзакций")

    attempts_total = len(HISTORY_RETRY_DELAYS) + 1
    while True:
        if stop_event is not None and stop_event.is_set():
            log.info("📥 Загрузка истории продаж приостановлена — продолжу при следующем запуске")
            return HISTORY_RUNNING
        state = history_state()
        page_no = state["pages"] + 1
        attempt = 0
        while True:
            attempt += 1
            try:
                current = _resolve_account(account)
                if current is None:
                    raise RuntimeError("нет подключения к Playerok")
                page = current.get_deals(count=HISTORY_PAGE_SIZE, after_cursor=state["cursor"])
                account_id = getattr(current, "id", None)
                break
            except Exception as e:
                error = _short_error(e)
                if attempt >= attempts_total:
                    with _lock:
                        history = _ensure_loaded()["history"]
                        history["status"] = HISTORY_ERROR
                        history["last_error"] = error
                        _save()
                    log.error(f"❌ История продаж: страница {page_no} не загрузилась за {attempt} попыток: {error}. "
                              f"Загрузка остановлена — продолжу с этой страницы при следующем запуске бота "
                              f"или по кнопке «🔁 Продолжить загрузку» в статистике по товарам")
                    return HISTORY_ERROR
                delay = HISTORY_RETRY_DELAYS[attempt - 1]
                log.warning(f"⚠️ История продаж: ошибка на странице {page_no} "
                            f"(попытка {attempt}/{attempts_total}): {error}. Повтор через {delay} с")
                if _wait(stop_event, delay, sleep):
                    log.info("📥 Загрузка истории продаж приостановлена — продолжу при следующем запуске")
                    return HISTORY_RUNNING

        deals = list(getattr(page, "deals", None) or [])
        deals = _enrich_missing_deals(current, deals, account_id, tx_by_deal, stop_event, sleep, log)
        page_info = getattr(page, "page_info", None)
        has_next = bool(getattr(page_info, "has_next_page", False))
        end_cursor = getattr(page_info, "end_cursor", None)
        done = apply_history_page(deals, end_cursor, has_next, account_id, tx_by_deal=tx_by_deal)
        state = history_state()
        log.info(f"📥 История продаж: страница {state['pages']} — сделок {len(deals)}, "
                 f"продаж просмотрено {state['seen']} из {HISTORY_LIMIT}, добавлено в базу {state['added']}")
        if done:
            log.info(f"✅ История продаж загружена: просмотрено {state['seen']}, добавлено {state['added']}, "
                     f"товаров в базе {products_count()}, период {_fmt_period(state)}")
            return HISTORY_DONE
        if _wait(stop_event, HISTORY_PAUSE_SECONDS, sleep):
            log.info("📥 Загрузка истории продаж приостановлена — продолжу при следующем запуске")
            return HISTORY_RUNNING


def start_history_import(account: Any, log: logging.Logger | None = None) -> bool:
    """Запускает загрузку истории в фоне, если она нужна и ещё не идёт."""
    global _import_thread
    if account is None or _resolve_account(account) is None or not history_needs_run():
        return False
    log = log or logger

    def _worker():
        try:
            run_history_import(account, log=log)
        except Exception as e:
            with _lock:
                history = _ensure_loaded()["history"]
                history["status"] = HISTORY_ERROR
                history["last_error"] = _short_error(e)
                _save()
            log.error(f"❌ Загрузка истории продаж прервана ошибкой: {_short_error(e)}")

    with _thread_lock:
        if _import_thread is not None and _import_thread.is_alive():
            return False
        _import_thread = threading.Thread(target=_worker, daemon=True, name="product-history-import")
        _import_thread.start()
    return True
