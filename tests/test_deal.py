"""Проверки /deal (задача 5): сравнение самого дешёвого лота со следующим похожим.

Без Telegram и сети: GiftService.deal на двойнике источника FakeGiftSource.
Проверяются дедупликация дублей одного подарка на двух маркетах, границы «до»,
критерии похожести, заявка на покупку, обязательная оговорка про комиссии
и лимит 4096.
"""

from bot.services.access import AccessPolicy
from bot.services.deal_service import format_percent
from bot.services.formatting import DEAL_DISCLAIMER
from bot.services.gift_service import GiftService
from bot.services.message_router import MessageRouter
from bot.services.texts import HELP_TEXT
from bot.sources.exceptions import SourceNetworkError
from bot.sources.models import (
    Attribute,
    BuyOrderResult,
    BuyOrderTop,
    Collection,
    CollectionAttributes,
    SearchResult,
)
from fakes import NOW, FakeGiftSource, make_lot

COLLECTIONS = [
    Collection(name="Xmas Stocking"),
    Collection(name="Lol Pop"),
]

ATTRIBUTES = {
    "Xmas Stocking": CollectionAttributes(
        name="Xmas Stocking",
        models=[Attribute("Snow", 30), Attribute("Rain", 12)],
        backdrops=[Attribute("Red", 20), Attribute("Blue", 10)],
        symbols=[Attribute("Star", 5)],
    )
}


def make_source(lots, **kwargs) -> FakeGiftSource:
    params = {
        "collections": COLLECTIONS,
        "attributes": ATTRIBUTES,
        "search_result": SearchResult(items=lots, count=len(lots)),
    }
    params.update(kwargs)
    return FakeGiftSource(**params)


def make_service(source: FakeGiftSource) -> GiftService:
    return GiftService(source, now_provider=lambda: NOW)  # type: ignore[arg-type]


def make_router(source: FakeGiftSource) -> MessageRouter:
    return MessageRouter(access=AccessPolicy("424242"), gift_service=make_service(source))


class TestDealBasics:
    def test_single_lot_compare_with_nothing(self):
        source = make_source([make_lot(number=1, price_nano=7_650_000_000)])
        text = make_service(source).deal("Xmas Stocking")
        assert "сравнить не с чем" in text
        assert DEAL_DISCLAIMER in text

    def test_equal_prices_zero_percent(self):
        lots = [
            make_lot(marketplace="MRKT", external_id="a", number=1, price_nano=8_000_000_000),
            make_lot(marketplace="TONNEL", external_id="b", number=2, price_nano=8_000_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "Разница: 0%" in text
        assert "цены равны" in text

    def test_difference_percent(self):
        lots = [
            make_lot(marketplace="MRKT", external_id="a", number=1, price_nano=7_650_000_000),
            make_lot(marketplace="TONNEL", external_id="b", number=2, price_nano=8_139_600_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "6.02%" in text
        assert "следующий лот дороже" in text

    def test_one_nanoton_difference_is_not_reported_as_equal(self):
        lots = [
            make_lot(external_id="a", number=1, price_nano=1_000_000_000),
            make_lot(external_id="b", number=2, price_nano=1_000_000_001),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "<0.01%" in text
        assert "0% — цены равны" not in text

    def test_shows_both_lots(self):
        lots = [
            make_lot(marketplace="MRKT", external_id="a", number=1, price_nano=7_650_000_000),
            make_lot(marketplace="TONNEL", external_id="b", number=2, price_nano=8_139_600_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "Самый дешёвый лот" in text
        assert "Следующий похожий лот" in text
        assert "MRKT" in text and "TONNEL" in text


class TestDedupe:
    def test_same_gift_on_two_markets_not_compared_with_itself(self):
        lots = [
            make_lot(marketplace="MRKT", external_id="a", number=7, price_nano=7_000_000_000),
            make_lot(marketplace="TONNEL", external_id="b", number=7, price_nano=7_500_000_000),
            make_lot(marketplace="MRKT", external_id="c", number=8, price_nano=9_000_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        # Следующий похожий — другой подарок (#8), а не дубль #7 на другом маркете.
        assert "#8 —" in text
        assert "9 TON" in text
        assert "22.22%" in text

    def test_dedupe_keeps_cheapest_copy(self):
        lots = [
            make_lot(marketplace="TONNEL", external_id="b", number=7, price_nano=7_500_000_000),
            make_lot(marketplace="MRKT", external_id="a", number=7, price_nano=7_000_000_000),
            make_lot(marketplace="MRKT", external_id="c", number=8, price_nano=9_000_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "7 TON (MRKT)" in text

    def test_missing_number_uses_marketplace_and_external_id_fallback(self):
        lots = [
            make_lot(marketplace="MRKT", external_id="same", number=None, price_nano=7_000_000_000),
            make_lot(marketplace="MRKT", external_id="same", number=None, price_nano=8_000_000_000),
            make_lot(marketplace="TONNEL", external_id="same", number=None, price_nano=9_000_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "9 TON (TONNEL)" in text
        assert "8 TON (MRKT)" not in text

    def test_lot_without_number_is_not_deduped(self):
        # Без номера подарок опознать нельзя — оба лота считаются разными.
        lots = [
            make_lot(marketplace="MRKT", external_id="a", number=None, price_nano=7_000_000_000),
            make_lot(marketplace="TONNEL", external_id="b", number=None, price_nano=7_500_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "Следующий похожий лот" in text
        assert "7.5 TON" in text


class TestPriceLimit:
    def test_does_not_send_price_range_to_source(self):
        lots = [
            make_lot(number=1, price_nano=7_650_000_000),
            make_lot(external_id="b", number=2, price_nano=8_139_600_000),
        ]
        source = make_source(lots)
        make_service(source).deal("Xmas Stocking; до=8")
        filters = source.search_calls[0]
        assert filters.price_min is None
        assert filters.price_max is None

    def test_next_lot_above_limit_is_found(self):
        # «до=8» не должно скрывать следующий лот за 8 — иначе сравнивать не с чем.
        lots = [
            make_lot(number=1, price_nano=7_650_000_000),
            make_lot(external_id="b", number=2, price_nano=8_139_600_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking; до=8")
        assert "8.1396 TON" in text
        assert "сравнить не с чем" not in text

    def test_cheapest_is_selected_within_limit(self):
        lots = [
            make_lot(number=1, price_nano=9_000_000_000),
            make_lot(external_id="b", number=2, price_nano=7_650_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking; до=8")
        assert "7.65 TON" in text
        assert "15%" in text  # (9 − 7.65) / 9 × 100

    def test_min_limit_applied_to_cheapest_only(self):
        lots = [
            make_lot(number=1, price_nano=5_000_000_000),
            make_lot(external_id="b", number=2, price_nano=7_000_000_000),
            make_lot(external_id="c", number=3, price_nano=9_000_000_000),
        ]
        source = make_source(lots)
        text = make_service(source).deal("Xmas Stocking; от=6; до=10")
        assert source.search_calls[0].price_min is None
        assert source.search_calls[0].price_max is None
        # Самый дешёвый в диапазоне — 7 TON, а не 5 TON.
        assert "7 TON" in text
        assert "5 TON" not in text


class TestMarkets:
    def test_deal_requests_all_markets(self):
        source = make_source([make_lot(number=1)])
        make_service(source).deal("Xmas Stocking; маркет=MRKT")
        filters = source.search_calls[0]
        assert filters.markets is None
        assert filters.marketplace is None

    def test_market_is_local_to_subject_but_not_to_next_lot(self):
        lots = [
            make_lot(marketplace="TONNEL", external_id="cheap-other", number=1, price_nano=6_000_000_000),
            make_lot(marketplace="MRKT", external_id="subject", number=2, price_nano=9_000_000_000),
            make_lot(marketplace="TONNEL", external_id="next-other", number=3, price_nano=10_000_000_000),
        ]
        source = make_source(lots)
        text = make_service(source).deal("Xmas Stocking; маркет=MRKT")
        assert "9 TON (MRKT)" in text
        assert "#3 —" in text
        assert "10 TON (TONNEL)" in text
        assert source.search_calls[0].markets is None

    def test_per_page_is_max_allowed_by_live_api(self):
        source = make_source([make_lot(number=1)])
        make_service(source).deal("Xmas Stocking")
        # Живой API отдаёт 400 на per_page > 20 (проверено вживую), поэтому
        # каждый запрос поиска /deal <= 20.
        assert source.search_calls[0].per_page == 20
        assert all(call.per_page <= 20 for call in source.search_calls)

    def test_ordering_is_price_asc(self):
        source = make_source([make_lot(number=1)])
        make_service(source).deal("Xmas Stocking")
        assert source.search_calls[0].ordering is not None
        assert source.search_calls[0].ordering.value == "PRICE_ASC"


class TestSimilarity:
    def test_next_must_have_same_model(self):
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, model="Snow"),
            make_lot(external_id="b", number=2, price_nano=7_100_000_000, model="Rain"),
            make_lot(external_id="c", number=3, price_nano=7_200_000_000, model="Snow"),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "#3 —" in text
        assert "7.2 TON" in text
        assert "#2 —" not in text

    def test_foreign_collection_is_removed_before_deduplication(self):
        lots = [
            make_lot(collection="Lol Pop", external_id="foreign", number=1, price_nano=1_000_000_000),
            make_lot(external_id="a", number=2, price_nano=8_000_000_000),
            make_lot(external_id="b", number=3, price_nano=10_000_000_000),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "8 TON (MRKT)" in text
        assert "1 TON (MRKT)" not in text
        assert "Lol Pop #1" not in text

    def test_unknown_models_are_not_a_confirmed_pair(self):
        lots = [
            make_lot(external_id="a", number=1, price_nano=7_000_000_000, model=None),
            make_lot(external_id="b", number=2, price_nano=8_000_000_000, model=None),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "модель основного лота неизвестна" in text
        assert "Следующий похожий лот" not in text

    def test_lot_number_match_does_not_confuse_two_and_twenty_one(self):
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, model="Snow"),
            make_lot(external_id="b", number=2, price_nano=7_100_000_000, model="Rain"),
            make_lot(external_id="c", number=21, price_nano=7_200_000_000, model="Snow"),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking")
        assert "#21 —" in text
        assert "#2 —" not in text

    def test_requested_backdrop_is_required(self):
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, backdrop="Red"),
            make_lot(external_id="b", number=2, price_nano=7_100_000_000, backdrop="Blue"),
            make_lot(external_id="c", number=3, price_nano=7_200_000_000, backdrop="Red"),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking; фон=Red")
        assert "#3 —" in text
        assert "#2 —" not in text

    def test_requested_symbol_is_required(self):
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, symbol="Star"),
            make_lot(external_id="b", number=2, price_nano=7_100_000_000, symbol="Heart"),
            make_lot(external_id="c", number=3, price_nano=7_200_000_000, symbol="Star"),
        ]
        text = make_service(make_source(lots)).deal("Xmas Stocking; символ=Star")
        assert "#3 —" in text
        assert "#2 —" not in text

    def test_number_filter_leaves_single_gift(self):
        # Заданный номер — это один и тот же подарок на разных маркетах:
        # дедупликация уберёт дубль, и сравнивать будет не с чем.
        lots = [
            make_lot(marketplace="MRKT", external_id="a", number=123, price_nano=7_000_000_000),
            make_lot(marketplace="TONNEL", external_id="b", number=123, price_nano=7_100_000_000),
        ]
        source = make_source(lots)
        text = make_service(source).deal("Xmas Stocking; номер=123")
        assert source.search_calls[0].number == 123
        assert "сравнить не с чем" in text


class TestBuyOrder:
    def test_collection_wide_order_is_labelled_honestly(self):
        top = BuyOrderTop(
            price_nano=7_850_100_000, marketplace="MRKT", collection="Xmas Stocking"
        )
        lots = [
            make_lot(number=1, price_nano=7_650_000_000),
            make_lot(external_id="b", number=2, price_nano=8_000_000_000),
        ]
        source = make_source(lots, buy_order_result=BuyOrderResult(levels=[], top=top))
        text = make_service(source).deal("Xmas Stocking")
        assert (
            "лучшая заявка на всю коллекцию (без фильтра по модели/фону/символу)"
            in text
        )
        assert "7.8501 TON" in text
        call = source.buy_order_calls[0]
        assert call["collection"] == "Xmas Stocking"
        # Модель не задана в команде — заявка запрашивается на модель самого
        # дешёвого лота (Snow по умолчанию в make_lot).
        assert call["model"] == "Snow"
        assert call["markets"] is None
        assert call["depth"] == 1

    def test_model_order_with_unknown_other_attributes_is_not_gift_order(self):
        top = BuyOrderTop(price_nano=7_850_100_000, marketplace="MRKT", model="Snow")
        lots = [
            make_lot(number=1, price_nano=7_650_000_000, model="Snow"),
            make_lot(external_id="b", number=2, price_nano=8_000_000_000, model="Snow"),
        ]
        source = make_source(lots, buy_order_result=BuyOrderResult(levels=[], top=top))
        text = make_service(source).deal("Xmas Stocking; модель=Snow")
        assert "не подтверждено" in text
        assert "на этот подарок" not in text
        assert "модель Snow" in text
        assert source.buy_order_calls[0]["model"] == "Snow"

    def test_fully_specified_matching_order_is_gift_order(self):
        top = BuyOrderTop(
            price_nano=7_850_100_000,
            marketplace="MRKT",
            model="Snow",
            backdrop="Red",
            symbol="Star",
        )
        lots = [
            make_lot(
                number=1,
                price_nano=7_650_000_000,
                model="Snow",
                backdrop="Red",
                symbol="Star",
            ),
            make_lot(
                external_id="b",
                number=2,
                price_nano=8_000_000_000,
                model="Snow",
                backdrop="Red",
                symbol="Star",
            ),
        ]
        source = make_source(lots, buy_order_result=BuyOrderResult(levels=[], top=top))
        text = make_service(source).deal("Xmas Stocking")
        assert "на этот подарок" in text

    def test_order_with_partially_unknown_attributes_is_not_claimed_as_same_gift(self):
        top = BuyOrderTop(
            price_nano=7_850_100_000,
            marketplace="MRKT",
            model="Snow",
            backdrop="Red",
        )
        lots = [
            make_lot(number=1, price_nano=7_650_000_000, model="Snow", backdrop=None),
            make_lot(external_id="b", number=2, price_nano=8_000_000_000, model="Snow"),
        ]
        source = make_source(lots, buy_order_result=BuyOrderResult(levels=[], top=top))
        text = make_service(source).deal("Xmas Stocking")
        assert "не подтверждено" in text
        assert "на этот подарок" not in text

    def test_order_without_known_lot_attribute_is_not_called_same_gift(self):
        top = BuyOrderTop(
            price_nano=7_850_100_000,
            marketplace="MRKT",
            model="Snow",
        )
        lots = [
            make_lot(number=1, price_nano=7_650_000_000, model="Snow", backdrop="Red"),
            make_lot(external_id="b", number=2, price_nano=8_000_000_000, model="Snow"),
        ]
        source = make_source(lots, buy_order_result=BuyOrderResult(levels=[], top=top))
        text = make_service(source).deal("Xmas Stocking")
        assert "заявка не ограничена фон" in text
        assert "на этот подарок" not in text

    def test_top_missing_but_levels_exist_is_reported_honestly(self):
        from bot.sources.models import BuyOrderLevel
        source = make_source(
            [make_lot(number=1)],
            buy_order_result=BuyOrderResult(
                top=None,
                levels=[BuyOrderLevel(price_nano=7_000_000_000)],
            ),
        )
        text = make_service(source).deal("Xmas Stocking")
        assert "top" in text
        assert "лучшая заявку не определяем" in text or "точную лучшую заявку не определяем" in text

    def test_no_order(self):
        source = make_source([make_lot(number=1, price_nano=7_650_000_000)])
        text = make_service(source).deal("Xmas Stocking")
        assert "Заявка на покупку: нет" in text

    def test_order_error_does_not_break_deal(self):
        lots = [
            make_lot(number=1, price_nano=7_650_000_000),
            make_lot(external_id="b", number=2, price_nano=8_000_000_000),
        ]
        source = make_source(lots, buy_order_error=SourceNetworkError("обрыв"))
        text = make_service(source).deal("Xmas Stocking")
        assert "заявка на покупку: не удалось получить" in text
        assert "Самый дешёвый лот" in text
        assert DEAL_DISCLAIMER in text


class TestEmptyAndErrors:
    def test_empty_result(self):
        text = make_service(make_source([])).deal("Xmas Stocking")
        assert "Ничего не найдено" in text
        assert DEAL_DISCLAIMER in text

    def test_collection_not_found(self):
        text = make_service(make_source([make_lot(number=1)])).deal("Не Существует")
        assert "не найдена" in text
        assert DEAL_DISCLAIMER in text

    def test_parse_error(self):
        text = make_service(make_source([make_lot(number=1)])).deal("")
        assert "не указана коллекция" in text
        assert DEAL_DISCLAIMER in text

    def test_source_error(self):
        source = make_source([make_lot(number=1)], search_error=SourceNetworkError("нет связи"))
        text = make_service(source).deal("Xmas Stocking")
        assert "сеть" in text or "таймаут" in text
        assert DEAL_DISCLAIMER in text

    def test_disclaimer_in_every_outcome(self):
        sources = [
            make_source([]),
            make_source([make_lot(number=1, price_nano=7_650_000_000)]),
            make_source(
                [make_lot(number=1, price_nano=7_650_000_000)],
                search_error=SourceNetworkError("нет связи"),
            ),
        ]
        for source in sources:
            assert DEAL_DISCLAIMER in make_service(source).deal("Xmas Stocking")
        assert DEAL_DISCLAIMER in make_service(make_source([])).deal("")


class TestPercent:
    def test_known_values(self):
        assert format_percent(0, 8_000_000_000) == "0"
        assert format_percent(489_600_000, 8_139_600_000) == "6.02"
        assert format_percent(1, 3) == "33.33"
        assert format_percent(2, 3) == "66.67"
        assert format_percent(1, 1) == "100"

    def test_no_float_artifacts(self):
        # 1/3 и 2/3 в float дали бы 33.33333333333333 — Decimal считает честно.
        assert format_percent(1, 3) == "33.33"
        assert format_percent(2, 3) == "66.67"


class TestRouterAndLimit:
    def test_router_deal(self):
        source = make_source([make_lot(number=1, price_nano=7_650_000_000)])
        reply = make_router(source).handle_message("/deal Xmas Stocking", 424242)
        assert "Самый дешёвый лот" in reply
        assert DEAL_DISCLAIMER in reply
        assert len(reply) <= 4096

    def test_help_mentions_deal(self):
        reply = make_router(make_source([])).handle_message("/help", 424242)
        assert "/deal" in reply
        assert "/deal Xmas Stocking" in reply

    def test_long_reply_truncated_with_disclaimer_intact(self):
        long_collection = "Очень Длинное Название Коллекции " * 60
        long_attr = "Модель С Очень Длинным Названием " * 20
        lots = [
            make_lot(
                collection=long_collection,
                model=long_attr,
                backdrop=long_attr,
                symbol=long_attr,
                number=1,
                price_nano=7_000_000_000,
            ),
            make_lot(
                collection=long_collection,
                model=long_attr,
                backdrop=long_attr,
                symbol=long_attr,
                external_id="b",
                number=2,
                price_nano=8_000_000_000,
            ),
        ]
        reply = make_router(make_source(lots)).handle_message("/deal Xmas Stocking", 424242)
        assert len(reply) <= 4096
        assert DEAL_DISCLAIMER in reply
        assert reply.endswith(DEAL_DISCLAIMER)


# -- Многостраничная загрузка и заявка по model лота (правка из проверки) --------

class PagingSource(FakeGiftSource):
    """Источник, отдающий заготовленные страницы вместо одного ответа.

    pages[i] — ответ на страницу (i + 1) с лотsами; страницы за пределом списка
    отдаются пустыми (конца выдачи).
    """

    def __init__(self, pages, **kwargs):
        super().__init__(**kwargs)
        self._pages = pages

    def search_lots(self, filters):
        self.search_calls.append(filters)
        if self.search_error is not None:
            raise self.search_error
        page = filters.page
        if page <= len(self._pages):
            return self._pages[page - 1]
        return SearchResult(items=[], count=0, page=page, pages=len(self._pages))


def paged_lots(*, count=20, base_price=7_000_000_000, start_number=1, collection="Xmas Stocking", model="Snow"):
    """Собрать `count` лотов одной коллекции и модели с разными номерами/ценами."""
    return [
        make_lot(
            number=start_number + i,
            price_nano=base_price + (start_number - 1 + i) * 100_000_000,
            collection=collection,
            model=model,
            external_id=f"id-{start_number + i}",
        )
        for i in range(count)
    ]


def paged_source(page_sizes, *, pages_hint=None, **kwargs) -> PagingSource:
    """Источник с page_sizes лотов на странице (например, [20, 20]).

    pages_hint — число страниц, которое отдаёт API (pages) на последней странице.
    """
    params = {
        "collections": COLLECTIONS,
        "attributes": ATTRIBUTES,
    }
    params.update(kwargs)
    pages = []
    for index, size in enumerate(page_sizes):
        start = page_sizes[: index] and sum(page_sizes[:index]) or 0
        items = paged_lots(count=size, start_number=start + 1)
        pages.append(
            SearchResult(
                items=items,
                count=sum(page_sizes),
                page=index + 1,
                pages=pages_hint,
            )
        )
    return PagingSource(pages, **params)


class TestPagination:
    def test_loads_multiple_pages_with_per_page_20(self):
        source = paged_source([20, 10], pages_hint=2)
        text = make_service(source).deal("Xmas Stocking")
        assert len(source.search_calls) == 2
        assert all(call.per_page <= 20 for call in source.search_calls)
        assert source.search_calls[0].page == 1
        assert source.search_calls[1].page == 2
        # Слитая выдача отсортирована по цене: самый дешёвый лот — #1.
        assert "#1 —" in text
        assert "7 TON" in text
        # Следующий похожий — #2; проверяем маркер целого номера.
        assert "#2 —" in text

    def test_stops_when_result_pages_reached(self):
        # API говорит, что страниц ровно 2 — на 3-ю не заходим.
        source = paged_source([20, 20], pages_hint=2)
        make_service(source).deal("Xmas Stocking")
        assert len(source.search_calls) == 2

    def test_stops_on_empty_page(self):
        # Первая страница непустая, вторая — пустая: считаем, что конец выдачи.
        source = paged_source([20], pages_hint=None)
        text = make_service(source).deal("Xmas Stocking")
        assert len(source.search_calls) == 2
        assert "#1 —" in text  # первая страница дошла до ответа

    def test_stops_at_page_cap_with_honest_note(self):
        # 5 страниц × 20 лотов = 100 лотов, все — один и тот же подарок
        # (дубли дедуплицируются в один). Литература по выдаче: pages=10.
        # Следующий лот не найден, но лимит страниц достигнут — пометка честно
        # говорит, что проверено первые 100 лотов, а не вся коллекция.
        pages = []
        for index in range(5):
            items = [
                make_lot(
                    number=1,
                    price_nano=7_000_000_000 + index * 100_000_000 + i * 10_000_000,
                    external_id=f"id-{index}-{i}",
                )
                for i in range(20)
            ]
            pages.append(SearchResult(items=items, count=100, page=index + 1, pages=10))
        source = PagingSource(pages, collections=COLLECTIONS, attributes=ATTRIBUTES)
        text = make_service(source).deal("Xmas Stocking")
        assert len(source.search_calls) == 5
        assert source.search_calls[-1].page == 5
        assert "первые 100 лотов" in text
        assert "не выполнялась" in text

    def test_cap_note_is_shown_even_when_next_found_on_last_page(self):
        # Даже при найденной паре неполная выборка должна быть честно помечена.
        source = paged_source([20, 20, 20, 20, 20], pages_hint=10)
        text = make_service(source).deal("Xmas Stocking")
        assert len(source.search_calls) == 5
        assert "Среди проверенных" in text
        assert "просмотрено 100 лотов" in text
        assert "лимит страниц достигнут" in text
        assert "#2 —" in text  # следующий похожий найден

    def test_search_calls_nonzero_marketplace_filter_absent(self):
        # Фильтр «маркет=...» всё равно не сужает поиск по страницам.
        source = paged_source([20], pages_hint=None)
        make_service(source).deal("Xmas Stocking; маркет=MRKT")
        for call in source.search_calls:
            assert call.markets is None
            assert call.marketplace is None


class TestBuyOrderBySubject:
    def test_order_requested_for_cheapest_lot_model(self):
        # Команда без модели — заявка запрашивается на модель самого дешёвого лота.
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, model="Snow"),
            make_lot(number=2, price_nano=8_000_000_000, model="Rain", external_id="b"),
        ]
        # Первый лот по цене — самый дешёвый (Snow); второй — другой атрибут.
        source = make_source(lots)
        text = make_service(source).deal("Xmas Stocking")
        assert source.buy_order_calls[0]["model"] == "Snow"
        # При этом заявка остаётся честно подписанной (нет model/backdrop/symbol).
        assert "Заявка на покупку" in text

    def test_order_not_requested_for_other_lot_model(self):
        # Заданный в команде маркет не сужается; заявка — по дешёвому лоту.
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, model="Snow", external_id="a"),
            make_lot(number=2, price_nano=8_000_000_000, model="Snow", external_id="b"),
        ]
        source = make_source(lots)
        make_service(source).deal("Xmas Stocking")
        assert source.buy_order_calls[0]["model"] == "Snow"
        assert source.buy_order_calls[0]["collection"] == "Xmas Stocking"

    def test_order_model_none_when_cheapest_lot_has_no_model(self):
        # У самого дешёвого лота модели нет — заявка без фильтра по модели.
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, model=None),
            make_lot(number=2, price_nano=8_000_000_000, model=None, external_id="b"),
        ]
        source = make_source(lots)
        make_service(source).deal("Xmas Stocking")
        assert source.buy_order_calls[0]["model"] is None

    def test_explicit_model_command_keeps_model(self):
        lots = [
            make_lot(number=1, price_nano=7_000_000_000, model="Snow", external_id="a"),
            make_lot(number=2, price_nano=8_000_000_000, model="Rain", external_id="b"),
        ]
        source = make_source(lots)
        make_service(source).deal("Xmas Stocking; модель=Snow")
        assert source.buy_order_calls[0]["model"] == "Snow"
