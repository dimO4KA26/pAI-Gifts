"""Общие правила отбора лотов для /deal, фильтров и уведомлений.

Модуль намеренно небольшой: он не меняет архитектуру, а не даёт трём
потребителям разъехаться в деталях дедупликации, группировки и постраничной
загрузки. Сеть выполняется источником; эта функция только собирает страницы.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Iterable, Optional

from bot.sources.base import GiftSource, SearchFilters
from bot.sources.models import Attribute, Lot


@dataclass(frozen=True)
class LotLoad:
    """Сырые лоты с информацией о полноте постраничной выборки."""

    items: list[Lot]
    pages_visited: int
    page_cap_hit: bool


def normalize_name(value: str) -> str:
    """Каноническое сравнение имени без регистра и лишних пробелов."""
    return " ".join(value.split()).casefold()


def attr_name(attr: Optional[Attribute]) -> Optional[str]:
    return attr.name if attr is not None else None


def same_name(left: Optional[str], right: Optional[str]) -> bool:
    """Сравнить известные имена; два неизвестных значения не равны."""
    if left is None or right is None:
        return False
    return normalize_name(left) == normalize_name(right)


def gift_key(lot: Lot) -> tuple[object, ...]:
    """Стабильный ключ дедупликации одного подарка.

    При наличии номера это коллекция + номер. Если номера нет, нельзя
    считать все лоты одной коллекции одинаковыми: используется пара
    ``(marketplace, external_id)``.
    """
    if lot.number is not None:
        return ("number", normalize_name(lot.collection), lot.number)
    return ("external", normalize_name(lot.marketplace), lot.external_id)


def dedupe_lots(lots: Iterable[Lot]) -> list[Lot]:
    """Оставить cheapest copy каждого подарка, не теряя лоты без номера."""
    seen: set[tuple[object, ...]] = set()
    result: list[Lot] = []
    # Сортировка здесь делает гарантию cheapest copy независимой от порядка
    # страниц и от того, какой из сервисов вызвал функцию.
    for lot in sorted(lots, key=lambda item: item.price_nano):
        key = gift_key(lot)
        if key in seen:
            continue
        seen.add(key)
        result.append(lot)
    return result


def group_key(lot: Lot, *, group_by_backdrop: bool = False) -> tuple[object, ...]:
    """Ключ группы: коллекция, модель и при необходимости фон.

    Коллекция обязательна в ключе: источник может вернуть чужой лот, и он не
    должен попасть в группу другого фильтра. Неизвестная модель остаётся
    ``None``; вызывающий отбор должен отдельно исключить такую группу.
    """
    model = attr_name(lot.model)
    backdrop = attr_name(lot.backdrop) if group_by_backdrop else None
    return (
        normalize_name(lot.collection),
        normalize_name(model) if model is not None else None,
        normalize_name(backdrop) if backdrop is not None else None,
    )


def load_lots(
    source: GiftSource,
    filters: SearchFilters,
    *,
    max_pages: int,
    per_page: int,
) -> LotLoad:
    """Загрузить страницы без дедупликации и без цены в запросе.

    ``page_cap_hit`` означает, что могла остаться непросмотренная выдача.
    Он установлен даже если на пятой странице уже найден подходящий лот:
    предупреждение о неполной выборке не зависит от наличия пары.
    """
    items: list[Lot] = []
    page_cap_hit = True
    pages_visited = 0
    for page in range(1, max_pages + 1):
        pages_visited = page
        result = source.search_lots(
            replace(filters, page=page, per_page=per_page)
        )
        items.extend(result.items)
        if not result.items:
            page_cap_hit = False
            break
        if result.pages is not None and page >= result.pages:
            page_cap_hit = False
            break
    return LotLoad(items=items, pages_visited=pages_visited, page_cap_hit=page_cap_hit)


def sample_note(
    *,
    viewed: int,
    unique: int,
    page_cap_hit: bool,
    max_pages: int,
    per_page: int,
) -> str:
    """Честная подпись об ограниченной выборке для ответа пользователю."""
    text = (
        f"ℹ️ Среди проверенных: просмотрено {viewed} лотов, "
        f"уникальных — {unique}."
    )
    if page_cap_hit:
        text += (
            f" Проверены первые {viewed} лотов; лимит страниц достигнут "
            f"({max_pages} страниц по {per_page}). Проверка неполная, "
            "похожие лоты могут быть глубже — даже если пара уже найдена. "
            "Дальнейшая проверка не выполнялась."
        )
    return text
