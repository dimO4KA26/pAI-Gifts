"""Общий интерфейс источника данных и параметры поиска.

Интерфейс (договор) ``GiftSource`` описывает, что обязан уметь КАЖДЫЙ источник,
одинаково для всех площадок. Логика бота (bot/services) работает только с ним
и не знает внутренностей конкретной площадки.

Код интерфейса — в задаче 3 плана (модуль Thermos). Новые площадки добавляются
отдельным модулем, реализующим тот же ``GiftSource``, и логика при этом не меняется.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from enum import Enum
from typing import Optional
from typing import Protocol

from .models import (
    BuyOrderResult,
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
    SalesPage,
)


class Ordering(str, Enum):
    """Сортировка выдачи поиска.

    PRICE_ASC — сначала дешёвые. По документации Thermos эта сортировка НЕ
    гарантирует строгого порядка по цене между разными маркетами, поэтому
    источник всегда пересортировывает лоты по цене локально.
    """

    PRICE_ASC = "PRICE_ASC"
    PRICE_DESC = "PRICE_DESC"


@dataclass
class SearchFilters:
    """Параметры поиска лотов (общие для любой площадки).

    Все поля необязательны, кроме page/per_page (имеют значения по умолчанию).
    Цены передаются в целых нанотонах (int), без дробей.
    """

    query: Optional[str] = None
    collection: Optional[str] = None
    model: Optional[str] = None
    backdrop: Optional[str] = None
    symbol: Optional[str] = None
    # Один маркет или список маркетов (markets имеет приоритет над marketplace).
    marketplace: Optional[str] = None
    markets: Optional[list[str]] = None
    # Диапазон цен в нанотонах. Обе границы обязательны вместе (по API Thermos).
    price_min: Optional[int] = None
    price_max: Optional[int] = None
    number: Optional[int] = None
    ordering: Optional[Ordering] = None
    page: int = 1
    per_page: int = 20


class GiftSource(ABC):
    """Общий интерфейс источника данных о подарках (лотах).

    Каждый источник (например, ThermosSource) реализует эти пять методов.
    """

    @abstractmethod
    def search_lots(self, filters: SearchFilters) -> SearchResult:
        """Найти лоты по фильтрам. Возвращает список лотов и общее число найденных."""

    @abstractmethod
    def get_lot(self, marketplace: str, external_id: str) -> Lot:
        """Получить один лот по его площадке и внешнему номеру (external_id)."""

    @abstractmethod
    def list_collections(self) -> list[Collection]:
        """Получить список коллекций (для подсказок фильтров)."""

    @abstractmethod
    def get_collection_attributes(self, collection_name: str) -> CollectionAttributes:
        """Получить модели, фоны и символы одной коллекции (подсказки фильтров)."""

    @abstractmethod
    def get_best_buy_order(
        self,
        collection: str,
        model: Optional[str] = None,
        backdrop: Optional[str] = None,
        symbol: Optional[str] = None,
        markets: Optional[list[str]] = None,
        depth: int = 1,
    ) -> BuyOrderResult:
        """Лучшие заявки на покупку по подарку (коллекция, модель, фон, символ).

        markets — список площадок, среди которых смотреть заявки.
        depth — глубина выборки (1..10, по умолчанию 1).
        """


class SalesSource(Protocol):
    """Descending raw pages; time bounds filter locally, never in HTTP query."""
    """Separate history capability; a listing source need not provide sales."""

    def fetch_sales(
        self, *, start_utime: int, end_utime: int,
        cursor: Optional[str] = None, limit: int = 100,
        wait_until_ready: bool = True,
    ) -> SalesPage: ...
