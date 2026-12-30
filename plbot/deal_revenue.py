"""
Единый расчёт чистой выручки продавца по сделкам Playerok (с учётом комиссии площадки).

На Playerok:
- ``item.price`` — полная цена для покупателя (без вычета комиссии Playerok);
- ``deal.transaction.value`` (и ``tx.value`` у SELL-транзакций) — фактическое зачисление продавцу
  уже после вычета комиссии;
- ``item.fee_multiplier`` / ``obtaining_type.fee_multiplier`` / ``category.fee_multiplier`` —
  множитель комиссии категории, используется как точный фоллбэк, если транзакция недоступна.
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

DEFAULT_PLAYEROK_FEE_RATE = 0.20  # стандартная комиссия Playerok (20%), если API не отдал ни tx.value, ни fee_multiplier

_ratio_lock = threading.Lock()
_observed_net_ratio: float | None = None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
        return num if num == num else None  # защита от NaN
    except (TypeError, ValueError):
        return None


def record_observed_ratio(gross_price: Any, net_value: Any) -> None:
    """Запоминает фактическую долю выплаты продавцу (net / gross) из реальных сделок аккаунта."""
    global _observed_net_ratio
    gross = _to_float(gross_price)
    net = _to_float(net_value)
    if gross is None or net is None or gross <= 0 or net <= 0 or net > gross:
        return
    ratio = net / gross
    if not (0.4 <= ratio <= 1.0):
        return
    with _ratio_lock:
        if _observed_net_ratio is None:
            _observed_net_ratio = ratio
        else:
            # Сглаженное скользящее среднее, чтобы адаптироваться под категорию продавца (10% / 15% / 20%)
            _observed_net_ratio = _observed_net_ratio * 0.7 + ratio * 0.3


def get_observed_net_ratio() -> float | None:
    with _ratio_lock:
        return _observed_net_ratio


def reset_observed_net_ratio() -> None:
    global _observed_net_ratio
    with _ratio_lock:
        _observed_net_ratio = None


def extract_fee_multiplier(item: Any) -> float | None:
    """Достаёт множитель комиссии из товара, типа получения или категории."""
    if item is None:
        return None
    candidates = (
        getattr(item, "fee_multiplier", None),
        getattr(getattr(item, "obtaining_type", None), "fee_multiplier", None),
        getattr(getattr(item, "category", None), "fee_multiplier", None),
    )
    for raw in candidates:
        fm = _to_float(raw)
        if fm is not None and fm > 0:
            return fm
    return None


def apply_fee_multiplier(gross_price: Any, fee_multiplier: Any) -> float | None:
    """
    Переводит цену для покупателя в выручку продавца по множителю комиссии Playerok:
    - 0.5 < fm < 1.0 (доля продавца, напр. 0.8 = 80%): gross * fm
    - 0 < fm <= 0.5 (ставка комиссии, напр. 0.2 = 20%): gross * (1 - fm)
    - 1.0 < fm < 2.0 (коэффициент наценки, напр. 1.2): gross / fm
    - fm == 1.0 (0% комиссия): gross
    """
    price = _to_float(gross_price)
    fm = _to_float(fee_multiplier)
    if price is None or price < 0 or fm is None or fm <= 0:
        return None
    if abs(fm - 1.0) < 1e-9:
        return round(price, 2)
    if 0.5 < fm < 1.0:
        return round(price * fm, 2)
    if 0.0 < fm <= 0.5:
        return round(price * (1.0 - fm), 2)
    if 1.0 < fm < 2.0:
        return round(price / fm, 2)
    return None


def estimate_net_from_item(item: Any, *, fallback_fee_rate: float = DEFAULT_PLAYEROK_FEE_RATE) -> tuple[float, bool]:
    """
    Оценивает выручку продавца по объекту товара (если transaction.value недоступен).
    Возвращает ``(amount, is_exact_multiplier)``.
    """
    price = _to_float(getattr(item, "price", None))
    if price is None or price <= 0:
        return 0.0, False

    fm = extract_fee_multiplier(item)
    by_fm = apply_fee_multiplier(price, fm)
    if by_fm is not None:
        return by_fm, True

    observed = get_observed_net_ratio()
    if observed is not None:
        return round(price * observed, 2), False

    rate = max(0.0, min(0.95, float(fallback_fee_rate)))
    return round(price * (1.0 - rate), 2), False


def resolve_deal_revenue(
    deal: Any,
    *,
    tx_by_deal: dict[str, dict[str, Any]] | None = None,
    fallback_fee_rate: float = DEFAULT_PLAYEROK_FEE_RATE,
) -> tuple[float, str]:
    """
    Определяет чистую выручку продавца по сделке.
    Возвращает ``(amount, source)``, где source — ``"transaction" | "tx_map" | "fee_multiplier" | "estimated" | "zero"``.
    """
    item = getattr(deal, "item", None)
    gross_price = _to_float(getattr(item, "price", None))

    tx = getattr(deal, "transaction", None)
    if tx is not None:
        tx_val = _to_float(getattr(tx, "value", None))
        if tx_val is not None:
            net = round(tx_val, 2)
            record_observed_ratio(gross_price, net)
            return net, "transaction"

    deal_id = str(getattr(deal, "id", "") or "").strip()
    if deal_id and tx_by_deal and deal_id in tx_by_deal:
        entry = tx_by_deal[deal_id]
        tx_val = _to_float(entry.get("value") if isinstance(entry, dict) else entry)
        if tx_val is not None:
            net = round(tx_val, 2)
            record_observed_ratio(gross_price, net)
            return net, "tx_map"

    if gross_price is not None and gross_price > 0:
        est, exact_fm = estimate_net_from_item(item, fallback_fee_rate=fallback_fee_rate)
        return est, ("fee_multiplier" if exact_fm else "estimated")

    return 0.0, "zero"


def extract_deal_premium_cost(deal: Any) -> float:
    """
    Возвращает расходы на Премиум-статус проданного товара (`item.priorityPrice`) в рублях.
    Если товар без Премиума (priority == DEFAULT или priorityPrice <= 0 / None) — возвращает 0.0.
    """
    item = getattr(deal, "item", None)
    if item is None:
        return 0.0
    priority = getattr(item, "priority", None)
    priority_name = getattr(priority, "name", str(priority) if priority is not None else "").upper()
    if priority_name == "DEFAULT":
        return 0.0
    raw = getattr(item, "priority_price", None)
    if raw is None:
        raw = getattr(item, "priorityPrice", None)
    val = _to_float(raw)
    if val is None or val <= 0:
        return 0.0
    return round(val, 2)


def fetch_sell_transactions_map(
    account: Any,
    *,
    max_deals: int = 350,
    max_pages: int = 20,
    pause_seconds: float = 1.0,
    stop_event: threading.Event | None = None,
    sleep: Callable[[float], Any] | None = None,
    log: logging.Logger | None = None,
) -> dict[str, dict[str, Any]]:
    """
    Загружает последние SELL-транзакции аккаунта и строит словарь
    ``deal_id -> {"value": float, "created_at": str | None}`` с точными суммами после комиссии Playerok.
    Ошибки не фатальны — возвращает то, что удалось собрать.
    """
    if account is None or not hasattr(account, "get_transactions"):
        return {}

    try:
        from playerokapi.enums import TransactionOperations
        sell_op = TransactionOperations.SELL
    except Exception:
        sell_op = None

    result: dict[str, dict[str, Any]] = {}
    cursor: str | None = None
    for page_no in range(1, max_pages + 1):
        if stop_event is not None and stop_event.is_set():
            break
        try:
            tx_page = account.get_transactions(count=24, operation=sell_op, after_cursor=cursor)
        except Exception as e:
            if log:
                log.debug("Не удалось загрузить страницу SELL-транзакций %d: %s", page_no, e)
            break

        transactions = list(getattr(tx_page, "transactions", None) or [])
        if not transactions:
            break

        for tx in transactions:
            deal_id = str(getattr(tx, "deal_id", "") or "").strip()
            val = _to_float(getattr(tx, "value", None))
            if deal_id and val is not None and deal_id not in result:
                result[deal_id] = {
                    "value": round(val, 2),
                    "created_at": getattr(tx, "created_at", None),
                }

        if len(result) >= max_deals:
            break

        page_info = getattr(tx_page, "page_info", None)
        has_next = bool(getattr(page_info, "has_next_page", False)) if page_info else False
        next_cursor = getattr(page_info, "end_cursor", None) if page_info else None
        if not has_next or not next_cursor or next_cursor == cursor:
            break
        cursor = next_cursor

        if pause_seconds > 0:
            if sleep is not None:
                sleep(pause_seconds)
            elif stop_event is not None:
                if stop_event.wait(pause_seconds):
                    break
            else:
                time.sleep(pause_seconds)

    return result
