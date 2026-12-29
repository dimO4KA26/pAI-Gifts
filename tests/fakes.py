"""Поддельные объекты для тестов слоя логики: источник, сообщения, время.

Сети и настоящего Telegram здесь нет: GiftService и MessageRouter проверяются
на FakeGiftSource (двойник общего интерфейса GiftSource), Telegram-слой — на
StubMessage с накопителем ответов.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from bot.sources.base import GiftSource, SearchFilters
from bot.sources.models import (
    Attribute,
    BuyOrderResult,
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
)

# Фиксированный «сейчас» для проверок unlock_date: aware-время в UTC.
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


def make_lot(
    *,
    marketplace: str = "MRKT",
    external_id: str = "id-1",
    collection: str = "Xmas Stocking",
    price_nano: int = 7_650_000_000,
    model: Optional[str] = "Snow",
    model_rarity: Optional[int] = 30,
    backdrop: Optional[str] = None,
    backdrop_rarity: Optional[int] = None,
    symbol: Optional[str] = None,
    symbol_rarity: Optional[int] = None,
    number: Optional[int] = None,
    unlock_date: Optional[str] = None,
) -> Lot:
    """Собрать общий Lot для тестов с минимальным набором полей."""

    def attr(name: Optional[str], rarity: Optional[int]) -> Optional[Attribute]:
        if name is None:
            return None
        return Attribute(name=name, rarity_per_mille=rarity)

    return Lot(
        marketplace=marketplace,
        external_id=external_id,
        collection=collection,
        price_nano=price_nano,
        model=attr(model, model_rarity),
        backdrop=attr(backdrop, backdrop_rarity),
        symbol=attr(symbol, symbol_rarity),
        number=number,
        unlock_date=unlock_date,
    )


class FakeGiftSource(GiftSource):
    """Источник-двойник: выдаёт заготовленные ответы и запоминает вызовы.

    Ошибки (в том числе SourceError) подставляются через *_error и будут
    выброшены при соответствующем вызове — так проверяется обработка ошибок.
    """

    def __init__(
        self,
        *,
        collections: Optional[list[Collection]] = None,
        attributes: Optional[dict[str, CollectionAttributes]] = None,
        search_result: Optional[SearchResult] = None,
        search_error: Optional[Exception] = None,
        collections_error: Optional[Exception] = None,
        attributes_error: Optional[Exception] = None,
        buy_order_result: Optional[BuyOrderResult] = None,
        buy_order_error: Optional[Exception] = None,
        lots: Optional[dict[tuple[str, str], Lot]] = None,
        get_lot_error: Optional[Exception] = None,
    ) -> None:
        self.lots = lots or {}
        self.get_lot_error = get_lot_error
        self.get_lot_calls: list[tuple[str, str]] = []
        self.collections = collections if collections is not None else []
        self.attributes = attributes if attributes is not None else {}
        self.search_result = search_result
        self.search_error = search_error
        self.collections_error = collections_error
        self.attributes_error = attributes_error
        self.buy_order_result = buy_order_result
        self.buy_order_error = buy_order_error
        self.search_calls: list[SearchFilters] = []
        self.attributes_calls: list[str] = []
        self.collections_calls = 0
        self.buy_order_calls: list[dict] = []

    def search_lots(self, filters: SearchFilters) -> SearchResult:
        self.search_calls.append(filters)
        if self.search_error is not None:
            raise self.search_error
        if self.search_result is not None:
            result = self.search_result
            if result.page is None:
                # Голый ответ без страницы/страниц: считаем его одной страницей,
                # чтобы цикл страниц /deal не ходил впустую.
                result = SearchResult(
                    items=list(result.items),
                    count=result.count,
                    page=filters.page,
                    pages=1,
                )
            return result
        return SearchResult(items=[], count=0, page=filters.page, pages=1)

    def get_lot(self, marketplace: str, external_id: str) -> Lot:
        self.get_lot_calls.append((marketplace, external_id))
        if self.get_lot_error is not None:
            raise self.get_lot_error
        return self.lots[(marketplace, external_id)]

    def list_collections(self) -> list[Collection]:
        self.collections_calls += 1
        if self.collections_error is not None:
            raise self.collections_error
        return self.collections

    def get_collection_attributes(self, collection_name: str) -> CollectionAttributes:
        self.attributes_calls.append(collection_name)
        if self.attributes_error is not None:
            raise self.attributes_error
        if collection_name in self.attributes:
            return self.attributes[collection_name]
        return CollectionAttributes(name=collection_name)

    def get_best_buy_order(
        self,
        collection: str,
        model: Optional[str] = None,
        backdrop: Optional[str] = None,
        symbol: Optional[str] = None,
        markets: Optional[list[str]] = None,
        depth: int = 1,
    ) -> BuyOrderResult:
        self.buy_order_calls.append(
            {
                "collection": collection,
                "model": model,
                "backdrop": backdrop,
                "symbol": symbol,
                "markets": markets,
                "depth": depth,
            }
        )
        if self.buy_order_error is not None:
            raise self.buy_order_error
        if self.buy_order_result is not None:
            return self.buy_order_result
        return BuyOrderResult(levels=[])


class StubFromUser:
    """Достаточно от Telegram-пользователя для тестов: числовой ID."""

    def __init__(self, user_id: int) -> None:
        self.id = user_id


class StubMessage:
    """Сообщение-двойник: текст, ID автора и накопитель отправленных ответов.

    ``replies`` — тексты ответов; ``reply_markups`` — переданные ``reply_markup``
    (InlineKeyboardMarkup или None), чтобы проверять отправку кнопок.
    """

    def __init__(self, text: Optional[str], user_id: int) -> None:
        self.text = text
        self.from_user = StubFromUser(user_id)
        self.replies: list[str] = []
        self.reply_markups: list[object] = []

    async def answer(self, text: str, **kwargs) -> None:
        self.replies.append(text)
        self.reply_markups.append(kwargs.get("reply_markup"))
