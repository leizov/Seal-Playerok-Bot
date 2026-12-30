import json
import logging
import os
import threading
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any

# Импорт путей из центрального модуля
import paths


STATS_FILE = paths.STATS_FILE
logger = logging.getLogger("seal.stats")

# Сколько дней хранить дневной журнал (чтобы файл не рос бесконечно).
DAILY_RETENTION_DAYS = 400

# Все записи статистики идут из разных потоков (daemon workers) — сериализуем.
_lock = threading.RLock()

# Дни, месяцы и часы статистики считаются по московскому времени,
# независимо от часового пояса сервера.
MSK_TZ = timezone(timedelta(hours=3))

# Для «Всё время» на графике: если дней больше — точки по неделям.
CHART_MAX_DAILY_POINTS = 92
# Почасовые данные нужны только для графика «за сегодня» — храним неделю.
HOURS_RETENTION_DAYS = 7

# Величины графиков
METRICS = ("count", "sum", "raises", "net")


def msk_now() -> datetime:
    """Текущее московское время без tzinfo."""
    return datetime.now(MSK_TZ).replace(tzinfo=None)


def msk_today() -> date:
    return msk_now().date()


def _empty_day() -> dict[str, Any]:
    return {
        "sales_count": 0,
        "sales_sum": 0.0,
        "refund_count": 0,
        "refund_sum": 0.0,
        "reviews_count": 0,
        "raises_sum": 0.0,
        "premium_sum": 0.0,
        "items": {},
        # Продажи по часам дня (МСК): "HH" -> [кол-во, сумма].
        "hours": {},
        # Траты на поднятия по часам: "HH" -> сумма.
        "raise_hours": {},
        # Возвраты по часам: "HH" -> сумма.
        "refund_hours": {},
        # Траты на Премиум-статус (priorityPrice) по часам: "HH" -> сумма.
        "premium_hours": {},
    }


@dataclass
class Stats:
    bot_launch_time: datetime | None
    month_started_at: datetime | None
    month_key: str
    sales_total_count: int
    reviews_total_count: int
    refund_total_count: int
    sales_total_sum: float
    refund_total_sum: float
    raises_total_sum: float
    sales_month_count: int
    reviews_month_count: int
    refund_month_count: int
    sales_month_sum: float
    refund_month_sum: float
    raises_month_sum: float
    # Расходы на Премиум-статус проданных товаров (item.priorityPrice).
    premium_total_sum: float = 0.0
    premium_month_sum: float = 0.0
    # Дата начала ведения дневного журнала (до неё есть только агрегаты).
    daily_started_at: datetime | None = None
    # С какого момента продажи и поднятия пишутся по часам (для графика «за сегодня»).
    hours_started_at: datetime | None = None
    # Дневной журнал: "YYYY-MM-DD" -> счётчики дня + items {name: {count, sum}}.
    daily: dict[str, dict[str, Any]] = field(default_factory=dict)


_stats = Stats(
    bot_launch_time=None,
    month_started_at=None,
    month_key="",
    sales_total_count=0,
    reviews_total_count=0,
    refund_total_count=0,
    sales_total_sum=0.0,
    refund_total_sum=0.0,
    raises_total_sum=0.0,
    sales_month_count=0,
    reviews_month_count=0,
    refund_month_count=0,
    sales_month_sum=0.0,
    refund_month_sum=0.0,
    raises_month_sum=0.0,
    premium_total_sum=0.0,
    premium_month_sum=0.0,
)


def get_stats() -> Stats:
    return _stats


def set_stats(new):
    global _stats
    with _lock:
        _stats = new
        ensure_month_window()
        save_stats()


def _month_key_now() -> str:
    return msk_now().strftime("%Y-%m")


def _earliest_daily_dt(daily: dict[str, Any] | None) -> datetime | None:
    if not isinstance(daily, dict) or not daily:
        return None
    earliest: date | None = None
    for key in daily:
        try:
            d = date.fromisoformat(str(key)[:10])
        except ValueError:
            continue
        if earliest is None or d < earliest:
            earliest = d
    if earliest is None:
        return None
    return datetime.combine(earliest, datetime.min.time())


def ensure_month_window():
    """Проверяет границу месяца и сбрасывает только месячные счётчики."""
    with _lock:
        earliest_dt = _earliest_daily_dt(_stats.daily)
        if _stats.daily_started_at is None:
            _stats.daily_started_at = earliest_dt or msk_now()
        elif earliest_dt is not None and earliest_dt.date() < _stats.daily_started_at.date():
            # Не допускаем, чтобы daily_started_at скрывал уже существующие дни в журнале
            _stats.daily_started_at = earliest_dt
        if _stats.hours_started_at is None:
            _stats.hours_started_at = msk_now()

        if _stats.month_key == "":
            _stats.month_key = _month_key_now()
            _stats.month_started_at = msk_now()
            return

        current_key = _month_key_now()
        if _stats.month_key == current_key:
            return

        _stats.month_key = current_key
        _stats.month_started_at = msk_now()
        _stats.sales_month_count = 0
        _stats.reviews_month_count = 0
        _stats.refund_month_count = 0
        _stats.sales_month_sum = 0.0
        _stats.refund_month_sum = 0.0
        _stats.raises_month_sum = 0.0
        _stats.premium_month_sum = 0.0


def _normalize_amount(value: Any) -> float:
    try:
        return round(float(value), 2)
    except Exception:
        return 0.0


def _today_key() -> str:
    return msk_today().isoformat()


def _day(key: str | None = None) -> dict[str, Any]:
    key = key or _today_key()
    day = _stats.daily.get(key)
    if not isinstance(day, dict):
        day = _empty_day()
        _stats.daily[key] = day
    else:
        for k, v in _empty_day().items():
            day.setdefault(k, v if not isinstance(v, dict) else {})
    return day


def _prune_daily():
    """Удаляет дни старше DAILY_RETENTION_DAYS и почасовые данные старше HOURS_RETENTION_DAYS."""
    today = msk_today()
    cutoff = (today - timedelta(days=DAILY_RETENTION_DAYS)).isoformat()
    for key in [k for k in _stats.daily if k < cutoff]:
        _stats.daily.pop(key, None)
    hours_cutoff = (today - timedelta(days=HOURS_RETENTION_DAYS)).isoformat()
    for key, day in _stats.daily.items():
        if key < hours_cutoff and isinstance(day, dict):
            day.pop("hours", None)
            day.pop("raise_hours", None)
            day.pop("refund_hours", None)
            day.pop("premium_hours", None)


def record_new_deal(amount: float, item_name: str | None = None, premium_cost: float = 0.0):
    with _lock:
        ensure_month_window()
        val = _normalize_amount(amount)
        prem = max(0.0, _normalize_amount(premium_cost))
        _stats.sales_total_count += 1
        _stats.sales_month_count += 1
        _stats.sales_total_sum = round(_stats.sales_total_sum + val, 2)
        _stats.sales_month_sum = round(_stats.sales_month_sum + val, 2)
        if prem > 0:
            _stats.premium_total_sum = round(_stats.premium_total_sum + prem, 2)
            _stats.premium_month_sum = round(_stats.premium_month_sum + prem, 2)

        now = msk_now()
        day = _day(now.date().isoformat())
        day["sales_count"] += 1
        day["sales_sum"] = round(day["sales_sum"] + val, 2)
        hour_key = f"{now.hour:02d}"
        hour = day["hours"].setdefault(hour_key, [0, 0.0])
        hour[0] = int(hour[0]) + 1
        hour[1] = round(float(hour[1]) + val, 2)
        if prem > 0:
            day["premium_sum"] = round(float(day.get("premium_sum", 0.0) or 0.0) + prem, 2)
            prem_hours = day.setdefault("premium_hours", {})
            prem_hours[hour_key] = round(float(prem_hours.get(hour_key, 0.0)) + prem, 2)
        name = str(item_name or "").strip()
        if name:
            item = day["items"].setdefault(name, {"count": 0, "sum": 0.0})
            item["count"] = int(item.get("count", 0)) + 1
            item["sum"] = round(float(item.get("sum", 0.0)) + val, 2)
        save_stats()


def record_review():
    with _lock:
        ensure_month_window()
        _stats.reviews_total_count += 1
        _stats.reviews_month_count += 1
        _day()["reviews_count"] += 1
        save_stats()


def record_refund(amount: float):
    with _lock:
        ensure_month_window()
        val = _normalize_amount(amount)
        _stats.refund_total_count += 1
        _stats.refund_month_count += 1
        _stats.refund_total_sum = round(_stats.refund_total_sum + val, 2)
        _stats.refund_month_sum = round(_stats.refund_month_sum + val, 2)
        now = msk_now()
        day = _day(now.date().isoformat())
        day["refund_count"] += 1
        day["refund_sum"] = round(day["refund_sum"] + val, 2)
        hour_key = f"{now.hour:02d}"
        refund_hours = day.setdefault("refund_hours", {})
        refund_hours[hour_key] = round(float(refund_hours.get(hour_key, 0.0)) + val, 2)
        save_stats()


def record_raise(amount: float):
    with _lock:
        ensure_month_window()
        val = _normalize_amount(amount)
        _stats.raises_total_sum = round(_stats.raises_total_sum + val, 2)
        _stats.raises_month_sum = round(_stats.raises_month_sum + val, 2)
        now = msk_now()
        day = _day(now.date().isoformat())
        day["raises_sum"] = round(day["raises_sum"] + val, 2)
        hour_key = f"{now.hour:02d}"
        day["raise_hours"][hour_key] = round(float(day["raise_hours"].get(hour_key, 0.0)) + val, 2)
        save_stats()


# ---------------------------------------------------------------------------
# Агрегаты по дневному журналу
# ---------------------------------------------------------------------------

def period_days(period: str, today: date | None = None) -> list[str]:
    """
    Ключи дней периода (по МСК):
    - today   — только сегодня, с 00:00;
    - week    — последние 7 дней, включая сегодня;
    - calweek — текущая календарная неделя: с понедельника по сегодня;
    - month   — с 1-го числа текущего календарного месяца по сегодня.
    """
    today = today or msk_today()
    if period == "today":
        start = today
    elif period == "week":
        start = today - timedelta(days=6)
    elif period == "calweek":
        start = today - timedelta(days=today.weekday())
    elif period == "month":
        start = today.replace(day=1)
    else:
        raise ValueError(f"Неизвестный период: {period}")
    days = (today - start).days + 1
    return [(start + timedelta(days=i)).isoformat() for i in range(days)]


def format_period_range(period: str, today: date | None = None) -> str:
    """Человекочитаемый диапазон дат периода: «23.12 — 29.12.2026» или «29.12.2026»."""
    if period not in ("today", "calweek", "week", "month"):
        return ""
    keys = period_days(period, today)
    if not keys:
        return ""
    first = date.fromisoformat(keys[0])
    last = date.fromisoformat(keys[-1])
    if first == last:
        return last.strftime("%d.%m.%Y")
    if first.year == last.year:
        return f"{first:%d.%m} — {last:%d.%m.%Y}"
    return f"{first:%d.%m.%Y} — {last:%d.%m.%Y}"


def summarize_days(keys: list[str]) -> dict[str, Any]:
    """Суммирует дневной журнал по указанным дням."""
    with _lock:
        result = _empty_day()
        items: dict[str, dict[str, Any]] = {}
        best_day: tuple[str, float, int] | None = None
        days_with_data = 0
        for key in keys:
            day = _stats.daily.get(key)
            if not isinstance(day, dict):
                continue
            days_with_data += 1
            for field_name in ("sales_count", "refund_count", "reviews_count"):
                result[field_name] += int(day.get(field_name, 0) or 0)
            for field_name in ("sales_sum", "refund_sum", "raises_sum", "premium_sum"):
                result[field_name] = round(result[field_name] + _normalize_amount(day.get(field_name, 0.0)), 2)
            for name, data in (day.get("items") or {}).items():
                agg = items.setdefault(name, {"count": 0, "sum": 0.0})
                agg["count"] += int(data.get("count", 0) or 0)
                agg["sum"] = round(agg["sum"] + _normalize_amount(data.get("sum", 0.0)), 2)
            day_sum = _normalize_amount(day.get("sales_sum", 0.0))
            day_count = int(day.get("sales_count", 0) or 0)
            if day_sum > 0 and (best_day is None or day_sum > best_day[1]):
                best_day = (key, day_sum, day_count)

        top_item = None
        if items:
            # Популярный = больше всего продаж; при равенстве — больше выручка.
            name, data = max(items.items(), key=lambda kv: (kv[1]["count"], kv[1]["sum"]))
            top_item = {"name": name, "count": data["count"], "sum": data["sum"]}

        result["items"] = items
        result["best_day"] = (
            {"date": best_day[0], "sum": best_day[1], "count": best_day[2]} if best_day else None
        )
        result["net_sum"] = round(
            result["sales_sum"] - result["refund_sum"] - result["premium_sum"] - result["raises_sum"], 2
        )
        result["top_item"] = top_item
        result["days_with_data"] = days_with_data
        return result


def _empty_point() -> dict[str, Any]:
    return {metric: None for metric in METRICS}


def _point(values: dict | None, raises_known: bool = True) -> dict[str, Any]:
    """Точка графика: продажи, выручка (после комиссии), поднятия и «чистыми» (выручка − возвраты − Премиум − поднятия)."""
    values = values or {}
    count = int(values.get("count", 0) or 0)
    total = round(float(values.get("sum", 0.0) or 0.0), 2)
    refunds = round(float(values.get("refunds", 0.0) or 0.0), 2)
    premium = round(float(values.get("premium", 0.0) or 0.0), 2)
    raises = round(float(values.get("raises", 0.0) or 0.0), 2) if raises_known else None
    return {
        "count": count,
        "sum": total,
        "raises": raises,
        "net": round(total - refunds - premium - raises, 2) if raises is not None else None,
    }


def _day_point(day_values: dict[str, dict], key: str, data_from: date | None, raises_from: date | None):
    day = date.fromisoformat(key)
    if data_from is not None and day < data_from:
        return _empty_point()
    return _point(day_values.get(key), raises_known=raises_from is None or day >= raises_from)


def _pack(labels: list[str], points: list[dict], unit: str, first: str | None, last: str | None) -> dict[str, Any]:
    return {
        "labels": labels,
        "metrics": {metric: [p[metric] for p in points] for metric in METRICS},
        "unit": unit,
        "first": first,
        "last": last,
    }


def series_by_days(day_values: dict[str, dict], keys: list[str], data_from: date | None = None,
                   raises_from: date | None = None) -> dict[str, Any]:
    """Точки по дням. day_values: "YYYY-MM-DD" -> {count, sum, raises[, refunds, premium]}."""
    labels = [f"{key[8:10]}.{key[5:7]}" for key in keys]
    points = [_day_point(day_values, key, data_from, raises_from) for key in keys]
    return _pack(labels, points, "day", keys[0] if keys else None, keys[-1] if keys else None)


def series_by_weeks(day_values: dict[str, dict], first: date, last: date, data_from: date | None = None,
                    raises_from: date | None = None) -> dict[str, Any]:
    """Точки по неделям (с понедельника): подпись — дата понедельника. Неделя без данных — None."""
    labels, points = [], []
    week = first - timedelta(days=first.weekday())
    while week <= last:
        days = [_day_point(day_values, (week + timedelta(days=i)).isoformat(), data_from, raises_from)
                for i in range(7) if week + timedelta(days=i) <= last]
        point = {}
        for metric in METRICS:
            known = [d[metric] for d in days if d[metric] is not None]
            point[metric] = round(sum(known), 2) if known else None
        if point["count"] is not None:
            point["count"] = int(point["count"])
        labels.append(week.strftime("%d.%m"))
        points.append(point)
        week += timedelta(days=7)
    return _pack(labels, points, "week", first.isoformat(), last.isoformat())


def series_for_span(day_values: dict[str, dict], first: date, last: date, data_from: date | None = None,
                    raises_from: date | None = None) -> dict[str, Any]:
    """По дням, если дней не больше CHART_MAX_DAILY_POINTS, иначе по неделям."""
    if first > last:
        first = last
    days = (last - first).days + 1
    if days <= CHART_MAX_DAILY_POINTS:
        keys = [(first + timedelta(days=i)).isoformat() for i in range(days)]
        return series_by_days(day_values, keys, data_from, raises_from)
    return series_by_weeks(day_values, first, last, data_from, raises_from)


def format_series_period(series: dict) -> str:
    """«01.11.2026 — 28.11.2026» или одна дата."""
    def fmt(key):
        try:
            return date.fromisoformat(key).strftime("%d.%m.%Y")
        except (TypeError, ValueError):
            return "—"
    first, last = series.get("first"), series.get("last")
    if not first or first == last:
        return fmt(last)
    return f"{fmt(first)} — {fmt(last)}"


def chart_series(period: str) -> dict[str, Any]:
    """
    Точки общего графика за период:
    - today — по часам с 00:00 до текущего часа;
    - calweek / week / month — по дням;
    - all — по дням журнала (или по неделям, если журнал длинный).
    Где данных нет (до начала дневного журнала или почасовой записи) — None.
    В ответе также data_from (с какого момента есть данные) и top_item периода.
    """
    with _lock:
        now = msk_now()
        today = now.date()
        earliest_dt = _earliest_daily_dt(_stats.daily)
        daily_from = _stats.daily_started_at
        if earliest_dt is not None and (daily_from is None or earliest_dt.date() < daily_from.date()):
            daily_from = earliest_dt
        if period == "today":
            day = _stats.daily.get(today.isoformat()) or {}
            hours = day.get("hours") or {}
            raise_hours = day.get("raise_hours") or {}
            refund_hours = day.get("refund_hours") or {}
            premium_hours = day.get("premium_hours") or {}
            started = _stats.hours_started_at
            labels, points = [], []
            for h in range(now.hour + 1):
                moment = datetime.combine(today, datetime.min.time()) + timedelta(hours=h + 1)
                if started is not None and moment <= started:
                    points.append(_empty_point())
                else:
                    count, total = hours.get(f"{h:02d}", [0, 0.0])
                    points.append(_point({
                        "count": count,
                        "sum": total,
                        "raises": raise_hours.get(f"{h:02d}", 0.0),
                        "refunds": refund_hours.get(f"{h:02d}", 0.0),
                        "premium": premium_hours.get(f"{h:02d}", 0.0),
                    }))
                labels.append(f"{h:02d}:00")
            series = _pack(labels, points, "hour", today.isoformat(), today.isoformat())
            series["data_from"] = started
            series["top_item"] = summarize_days([today.isoformat()]).get("top_item")
            return series

        day_values = {
            key: {
                "count": int(day.get("sales_count", 0) or 0),
                "sum": _normalize_amount(day.get("sales_sum", 0.0)),
                "raises": _normalize_amount(day.get("raises_sum", 0.0)),
                "refunds": _normalize_amount(day.get("refund_sum", 0.0)),
                "premium": _normalize_amount(day.get("premium_sum", 0.0)),
            }
            for key, day in _stats.daily.items() if isinstance(day, dict)
        }
        data_from = daily_from.date() if daily_from else None
        if period in ("calweek", "week", "month"):
            keys = period_days(period, today)
            series = series_by_days(day_values, keys, data_from)
        else:
            keys = sorted(day_values)
            try:
                first = date.fromisoformat(keys[0]) if keys else today
            except ValueError:
                first = today
            if data_from is not None and data_from < first:
                first = data_from
            series = series_for_span(day_values, first, today, data_from)
            keys = [k for k in sorted(day_values) if k >= first.isoformat()]
        series["data_from"] = daily_from
        series["top_item"] = summarize_days(keys).get("top_item")
        return series


def _from_legacy(data: dict[str, Any]) -> dict[str, Any]:
    """
    Миграция старого формата:
    deals_completed -> sales_total_count
    earned_money -> sales_total_sum
    refunded_money -> refund_total_sum
    Дневного журнала в старых файлах нет — он начинается с момента обновления.
    """
    daily = data.get("daily")
    migrated = {
        "bot_launch_time": data.get("bot_launch_time"),
        "month_started_at": data.get("month_started_at"),
        "month_key": data.get("month_key", ""),
        "sales_total_count": int(data.get("sales_total_count", data.get("deals_completed", 0)) or 0),
        "reviews_total_count": int(data.get("reviews_total_count", 0) or 0),
        "refund_total_count": int(data.get("refund_total_count", 0) or 0),
        "sales_total_sum": _normalize_amount(data.get("sales_total_sum", data.get("earned_money", 0.0))),
        "refund_total_sum": _normalize_amount(data.get("refund_total_sum", data.get("refunded_money", 0.0))),
        "raises_total_sum": _normalize_amount(data.get("raises_total_sum", 0.0)),
        "sales_month_count": int(data.get("sales_month_count", 0) or 0),
        "reviews_month_count": int(data.get("reviews_month_count", 0) or 0),
        "refund_month_count": int(data.get("refund_month_count", 0) or 0),
        "sales_month_sum": _normalize_amount(data.get("sales_month_sum", 0.0)),
        "refund_month_sum": _normalize_amount(data.get("refund_month_sum", 0.0)),
        "raises_month_sum": _normalize_amount(data.get("raises_month_sum", 0.0)),
        "premium_total_sum": _normalize_amount(data.get("premium_total_sum", 0.0)),
        "premium_month_sum": _normalize_amount(data.get("premium_month_sum", 0.0)),
        "daily_started_at": data.get("daily_started_at"),
        "hours_started_at": data.get("hours_started_at"),
        "daily": daily if isinstance(daily, dict) else {},
    }
    return migrated


def _parse_dt(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except Exception:
        return None


def save_stats():
    """Сохраняет статистику в файл (атомарно, через временный файл)."""
    with _lock:
        try:
            os.makedirs(os.path.dirname(STATS_FILE), exist_ok=True)
            ensure_month_window()
            _prune_daily()
            data = asdict(_stats)
            for key in ("bot_launch_time", "month_started_at", "daily_started_at", "hours_started_at"):
                if data.get(key):
                    data[key] = data[key].isoformat()

            tmp_path = f"{STATS_FILE}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f, indent=4, ensure_ascii=False)
            os.replace(tmp_path, STATS_FILE)
        except Exception as e:
            logger.error("Ошибка при сохранении статистики: %s", e)


def load_stats():
    """Загружает статистику из файла"""
    global _stats
    with _lock:
        try:
            if os.path.exists(STATS_FILE):
                with open(STATS_FILE, "r", encoding="utf-8") as f:
                    data = json.load(f)

                data = _from_legacy(data)
                for key in ("bot_launch_time", "month_started_at", "daily_started_at", "hours_started_at"):
                    data[key] = _parse_dt(data.get(key))

                _stats = Stats(**data)
                ensure_month_window()
                logger.info("Статистика успешно загружена из файла")
            else:
                logger.warning("Файл статистики не найден, используются значения по умолчанию")
                ensure_month_window()
        except Exception as e:
            logger.error("Ошибка при загрузке статистики: %s", e)
            logger.warning("Используются значения по умолчанию")
            ensure_month_window()
