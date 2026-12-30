"""Проверки сохранённых фильтров и отбора лотов (задача 7): /add, /filters, /delete.

Без Telegram и сети: FilterService на двойнике источника, временная SQLite
через tmp_path. Проверяются разбор /add (валидный, опечатки с подсказками,
без коллекции, плохой процент, «до=10.5» в точные нанотоны), лимит 5,
/filters, /delete и отбор: страницы по per_page<=20 (не больше 5), группировка
по моделям, max_price применяется после сравнения, разница % точно без float,
дубли одного подарка не сравниваются сами с собой, повтор отсекается
хранилищем, снижение цены проходит как новое событие.
"""

import asyncio
from decimal import Decimal
from pathlib import Path
from typing import Optional

import pytest

from bot.services.access import AccessPolicy
from bot.services.errors import SearchCommandError
from bot.services.filter_parsing import parse_add_command
from bot.services.filter_service import FilterService
from bot.services.formatting import DEAL_DISCLAIMER
from bot.services.gift_service import GiftService
from bot.services.message_router import MessageRouter
from bot.services.texts import (
    DENIAL_TEXT,
    FILTERS_UNAVAILABLE_TEXT,
    SETUP_HINT_TEXT,
)
from bot.telegram.handlers import handle_message
from bot.sources.base import SearchFilters
from bot.sources.exceptions import SourceNetworkError
from bot.sources.models import (
    Attribute,
    Collection,
    CollectionAttributes,
    Lot,
    SearchResult,
)
from bot.storage.database import MAX_FILTERS, FilterStorage, SavedFilter
from fakes import NOW, FakeGiftSource, StubMessage, make_lot

TON = 1_000_000_000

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


class PagedSource(FakeGiftSource):
    """Источник-двойник со страницами выдачи: pages[i] — лоты страницы i+1."""

    def __init__(
        self,
        pages: list[list[Lot]],
        *,
        pages_total: int,
    ) -> None:
        super().__init__(collections=COLLECTIONS, attributes=ATTRIBUTES)
        self.pages = pages
        self.pages_total = pages_total

    def search_lots(self, filters: SearchFilters) -> SearchResult:
        self.search_calls.append(filters)
        index = filters.page - 1
        if 0 <= index < len(self.pages):
            items = list(self.pages[index])
        else:
            items = []
        return SearchResult(
            items=items,
            count=sum(len(page) for page in self.pages),
            page=filters.page,
            pages=self.pages_total,
        )


@pytest.fixture
def storage(tmp_path: Path):
    store = FilterStorage(tmp_path / "bot.db")
    yield store
    store.close()


def make_service(source: FakeGiftSource, storage: FilterStorage) -> FilterService:
    return FilterService(source, storage, now_provider=lambda: NOW)  # type: ignore[arg-type]


def plain_source() -> FakeGiftSource:
    return FakeGiftSource(collections=COLLECTIONS, attributes=ATTRIBUTES)


def saved_filter(storage: FilterStorage, **kwargs) -> SavedFilter:
    """Фильтр напрямую в хранилище (канонические имена уже известны)."""
    kwargs.setdefault("collection", "Xmas Stocking")
    return storage.add_filter(**kwargs)


class TestParseAddCommand:
    def test_minimal_defaults(self) -> None:
        parsed = parse_add_command("Xmas Stocking")
        assert parsed.collection == "Xmas Stocking"
        assert parsed.model is None
        assert parsed.backdrop is None
        assert parsed.max_price_nano is None
        assert parsed.min_diff_percent == Decimal("10")

    def test_full_and_exact_nanotons(self) -> None:
        parsed = parse_add_command(
            "Xmas Stocking; модель=Snow; фон=Red; до=10.5; разница=25"
        )
        assert parsed.model == "Snow"
        assert parsed.backdrop == "Red"
        # «до=10.5» TON — точно 10.5 миллиарда нанотонов, без float.
        assert parsed.max_price_nano == 10_500_000_000
        assert parsed.min_diff_percent == Decimal("25")

    def test_do_comma_decimal(self) -> None:
        parsed = parse_add_command("Xmas Stocking; до=10,5")
        assert parsed.max_price_nano == 10_500_000_000

    def test_missing_collection_raises(self) -> None:
        for bad in ("", "   ", "; модель=Snow"):
            with pytest.raises(SearchCommandError):
                parse_add_command(bad)


class TestAddFilter:
    def test_valid_minimal(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.add_filter("Xmas Stocking")
        assert "ID=1" in text
        assert "Xmas Stocking" in text
        saved = storage.list_filters()
        assert len(saved) == 1
        assert saved[0].min_diff_percent == Decimal("10")

    def test_valid_full(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.add_filter(
            "Xmas Stocking; модель=Snow; фон=Red; до=10.5; разница=25"
        )
        assert "ID=1" in text
        saved = storage.list_filters()[0]
        assert saved.model == "Snow"
        assert saved.backdrop == "Red"
        assert saved.max_price_nano == 10_500_000_000
        assert saved.min_diff_percent == Decimal("25")

    def test_collection_typo_suggests(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.add_filter("Xmas Stoking")
        assert "не найдена" in text
        assert "Xmas Stocking" in text  # подсказка difflib
        assert storage.count_filters() == 0

    def test_model_typo_suggests(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.add_filter("Xmas Stocking; модель=Snw")
        assert "Snow" in text
        assert storage.count_filters() == 0

    def test_without_collection(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        for bad in ("", "; модель=Snow"):
            text = service.add_filter(bad)
            assert "не указана коллекция" in text
        assert storage.count_filters() == 0

    def test_bad_percent(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        for bad in ("0", "100", "150", "abc", "-5", "10%"):
            text = service.add_filter(f"Xmas Stocking; разница={bad}")
            assert "разница" in text, bad
        assert storage.count_filters() == 0

    def test_percent_boundaries_and_fraction(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        assert "сохранён" in service.add_filter("Xmas Stocking; разница=99")
        assert "сохранён" in service.add_filter("Xmas Stocking; разница=12.5")
        percents = [item.min_diff_percent for item in storage.list_filters()]
        assert percents == [Decimal("99"), Decimal("12.5")]

    def test_bad_max_price(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.add_filter("Xmas Stocking; до=abc")
        assert "не похожа на число" in text
        assert storage.count_filters() == 0

    def test_price_above_sqlite_limit_is_user_error(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.add_filter("Xmas Stocking; до=9999999999")
        assert "слишком большая" in text
        assert "внутренняя ошибка" not in text.lower()
        assert storage.count_filters() == 0

    def test_unknown_key_and_bare_part(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        assert "неизвестный ключ" in service.add_filter("Xmas Stocking; цвет=Red")
        assert "не понял часть" in service.add_filter("Xmas Stocking; модель")
        assert storage.count_filters() == 0

    def test_limit_five_filters(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        for _ in range(MAX_FILTERS):
            assert "сохранён" in service.add_filter("Xmas Stocking")
        text = service.add_filter("Xmas Stocking")
        assert "лимит" in text.lower()
        assert str(MAX_FILTERS) in text
        assert storage.count_filters() == MAX_FILTERS


class TestListAndDelete:
    def test_filters_empty(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.list_filters()
        assert "пока нет" in text
        assert "/add" in text

    def test_filters_lists_conditions(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        service.add_filter(
            "Xmas Stocking; модель=Snow; фон=Red; до=10.5; разница=15"
        )
        text = service.list_filters()
        assert "ID=1" in text
        assert "Xmas Stocking" in text
        assert "Snow" in text
        assert "Red" in text
        assert "10.5" in text
        assert "15%" in text

    def test_delete_success(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        service.add_filter("Xmas Stocking; модель=Snow")
        text = service.delete_filter("1")
        assert "удалён" in text
        assert "ID=1" in text
        assert storage.count_filters() == 0
        assert storage.get_filter(1) is None

    def test_delete_nonexistent(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        service.add_filter("Xmas Stocking")
        text = service.delete_filter("999")
        assert "ID=999" in text
        assert "нет" in text
        assert storage.count_filters() == 1

    def test_delete_bad_id_format(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        service.add_filter("Xmas Stocking")
        for bad in ("", "abc", "1.5", "-1", "0"):
            text = service.delete_filter(bad)
            assert "ID" in text, bad
        assert storage.count_filters() == 1


class TestSelectionPaging:
    def test_pages_merged_resorted_and_stop_at_last(self, storage: FilterStorage) -> None:
        source = PagedSource(
            pages=[
                [make_lot(external_id="s2", number=2, price_nano=12 * TON)],
                [make_lot(external_id="s1", number=1, price_nano=8 * TON)],
                [make_lot(external_id="s3", number=3, price_nano=13 * TON)],
            ],
            pages_total=3,
        )
        service = make_service(source, storage)
        saved = saved_filter(storage)

        deals = service.find_new_deals(saved)

        assert [call.page for call in source.search_calls] == [1, 2, 3]
        assert all(call.per_page == 20 for call in source.search_calls)
        assert all(call.per_page <= 20 for call in source.search_calls)
        assert len(deals) == 1
        # Слияние и пересортировка по цене работают через границы страниц.
        assert deals[0].subject.external_id == "s1"
        assert deals[0].subject.price_nano == 8 * TON
        assert deals[0].next_lot.external_id == "s2"

    def test_stop_on_empty_page(self, storage: FilterStorage) -> None:
        source = PagedSource(
            pages=[
                [
                    make_lot(external_id="a", number=1, price_nano=8 * TON),
                    make_lot(external_id="b", number=2, price_nano=10 * TON),
                ],
                [],
            ],
            pages_total=5,
        )
        service = make_service(source, storage)
        deals = service.find_new_deals(saved_filter(storage))
        assert [call.page for call in source.search_calls] == [1, 2]
        assert len(deals) == 1

    def test_five_page_cap(self, storage: FilterStorage) -> None:
        pages = [
            [make_lot(external_id=f"p{i}", number=i, price_nano=(7 + i) * TON)]
            for i in range(1, 6)
        ]
        source = PagedSource(pages=pages, pages_total=99)
        service = make_service(source, storage)
        deals = service.find_new_deals(saved_filter(storage))
        assert len(source.search_calls) == 5
        assert [call.page for call in source.search_calls] == [1, 2, 3, 4, 5]
        assert all(call.per_page <= 20 for call in source.search_calls)
        assert len(deals) == 1

    def test_check_marks_limited_sample_even_when_pair_is_found(self, storage: FilterStorage) -> None:
        pages = [
            [make_lot(external_id=f"p{index}", number=index + 1, price_nano=(7 + index) * TON)]
            for index in range(5)
        ]
        source = PagedSource(pages=pages, pages_total=99)
        service = make_service(source, storage)
        saved_filter(storage)
        text = service.check_filters("").text
        assert "Среди проверенных" in text
        assert "просмотрено 5 лотов" in text
        assert "уникальных — 5" in text
        assert "лимит страниц достигнут" in text
        assert "найдено новых: 1" in text

    def test_check_marks_limited_sample_when_no_pair_exists(self, storage: FilterStorage) -> None:
        pages = [
            [make_lot(external_id=f"duplicate-{index}", number=1, price_nano=(8 + index) * TON)]
            for index in range(5)
        ]
        service = make_service(PagedSource(pages=pages, pages_total=99), storage)
        saved_filter(storage)
        text = service.check_filters("")
        assert "новых выгодных лотов не найдено" in text
        assert "Среди проверенных" in text
        assert "просмотрено 5 лотов" in text
        assert "уникальных — 1" in text
        assert "лимит страниц достигнут" in text

    def test_no_price_filter_and_all_markets_in_request(self, storage: FilterStorage) -> None:
        source = PagedSource(
            pages=[[make_lot(external_id="a", number=1, price_nano=8 * TON),
                    make_lot(external_id="b", number=2, price_nano=20 * TON)]],
            pages_total=1,
        )
        service = make_service(source, storage)
        saved = saved_filter(storage, max_price_nano=10 * TON)
        service.find_new_deals(saved)
        for call in source.search_calls:
            assert call.price_min is None
            assert call.price_max is None
            assert call.markets is None
            assert call.marketplace is None


class TestSelectionGrouping:
    def grouping_source(self) -> PagedSource:
        lots = [
            make_lot(external_id="s1", number=1, model="Snow", price_nano=8 * TON),
            make_lot(external_id="s2", number=2, model="Snow", price_nano=10 * TON),
            make_lot(external_id="r1", number=3, model="Rain", price_nano=5 * TON),
            make_lot(external_id="r2", number=4, model="Rain", price_nano=5_500_000_000),
        ]
        return PagedSource(pages=[lots], pages_total=1)

    def test_grouping_by_models_threshold(self, storage: FilterStorage) -> None:
        # Snow: (10-8)/10 = 20% >= 10 проходит; Rain: ~9.09% < 10 — нет.
        service = make_service(self.grouping_source(), storage)
        deals = service.find_new_deals(saved_filter(storage))
        assert {deal.subject.model.name for deal in deals} == {"Snow"}  # type: ignore[union-attr]

    def test_grouping_by_models_lower_threshold(self, storage: FilterStorage) -> None:
        service = make_service(self.grouping_source(), storage)
        deals = service.find_new_deals(
            saved_filter(storage, min_diff_percent=Decimal("5"))
        )
        assert {deal.subject.model.name for deal in deals} == {"Snow", "Rain"}  # type: ignore[union-attr]

    def test_model_filter_enforced_locally_and_in_request(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="s1", number=1, model="Snow", price_nano=8 * TON),
            make_lot(external_id="s2", number=2, model="Snow", price_nano=10 * TON),
            # Rain с большой разницей не должна попасть при фильтре по Snow,
            # даже если источник прислал лишнее вопреки запросу.
            make_lot(external_id="r1", number=3, model="Rain", price_nano=5 * TON),
            make_lot(external_id="r2", number=4, model="Rain", price_nano=11 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        deals = service.find_new_deals(saved_filter(storage, model="Snow"))
        assert source.search_calls[0].model == "Snow"
        assert {deal.subject.model.name for deal in deals} == {"Snow"}  # type: ignore[union-attr]

    def test_backdrop_ignored_when_not_set_in_filter(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="a", number=1, backdrop="Red", price_nano=8 * TON),
            make_lot(external_id="b", number=2, backdrop="Blue", price_nano=10 * TON),
            make_lot(external_id="c", number=3, backdrop="Red", price_nano=12 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        deals = service.find_new_deals(saved_filter(storage))
        # Без фона в фильтре группа одна (по модели Snow): 8 против 10,
        # разница фона синего лота не мешает сравнению.
        assert len(deals) == 1
        assert deals[0].next_lot.external_id == "b"
        assert deals[0].next_lot.price_nano == 10 * TON
        assert source.search_calls[0].backdrop is None

    def test_backdrop_groups_when_set_in_filter(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="a", number=1, backdrop="Red", price_nano=8 * TON),
            make_lot(external_id="b", number=2, backdrop="Blue", price_nano=10 * TON),
            make_lot(external_id="c", number=3, backdrop="Red", price_nano=12 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        deals = service.find_new_deals(saved_filter(storage, backdrop="Red"))
        # С фоном Red в фильтре: синий лот не участвует, следующий — красный за 12.
        assert source.search_calls[0].backdrop == "Red"
        assert len(deals) == 1
        assert deals[0].subject.external_id == "a"
        assert deals[0].next_lot.external_id == "c"
        assert deals[0].next_lot.price_nano == 12 * TON

    def test_unknown_models_do_not_form_automatic_pair(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="unknown-a", number=1, model=None, price_nano=8 * TON),
            make_lot(external_id="unknown-b", number=2, model=None, price_nano=10 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        assert service.find_new_deals(saved_filter(storage)) == []

    def test_foreign_collection_cannot_join_automatic_group(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(collection="Lol Pop", external_id="foreign-a", number=1, price_nano=5 * TON),
            make_lot(collection="Lol Pop", external_id="foreign-b", number=2, price_nano=6 * TON),
            make_lot(external_id="target", number=3, price_nano=8 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        assert service.find_new_deals(saved_filter(storage)) == []

    def test_single_lot_in_group_no_deal(self, storage: FilterStorage) -> None:
        source = PagedSource(
            pages=[[make_lot(external_id="a", number=1, price_nano=8 * TON)]],
            pages_total=1,
        )
        service = make_service(source, storage)
        assert service.find_new_deals(saved_filter(storage)) == []

    def test_equal_prices_no_deal_at_default_threshold(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="a", number=1, price_nano=8 * TON),
            make_lot(external_id="b", number=2, price_nano=8 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        assert service.find_new_deals(saved_filter(storage)) == []


class TestSelectionMaxPriceAfterCompare:
    def test_next_lot_above_max_still_compared(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="a", number=1, price_nano=8 * TON),
            make_lot(external_id="b", number=2, price_nano=20 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        saved = saved_filter(storage, max_price_nano=10 * TON)
        deals = service.find_new_deals(saved)
        # Следующий лот (20 TON) дороже «до=10», но сравнение уже состоялось:
        # иначе до него поиск с ценой в запросе просто не дошёл бы.
        assert len(deals) == 1
        assert deals[0].next_lot.price_nano == 20 * TON
        assert deals[0].difference_text == "60"

    def test_subject_above_max_excluded_after_compare(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="a", number=1, price_nano=12 * TON),
            make_lot(external_id="b", number=2, price_nano=20 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        saved = saved_filter(storage, max_price_nano=10 * TON)
        assert service.find_new_deals(saved) == []


class TestSelectionPercentExact:
    def source_with(self, subject_nano: int, next_nano: int) -> PagedSource:
        lots = [
            make_lot(external_id="a", number=1, price_nano=subject_nano),
            make_lot(external_id="b", number=2, price_nano=next_nano),
        ]
        return PagedSource(pages=[lots], pages_total=1)

    def test_exactly_threshold_passes(self, storage: FilterStorage) -> None:
        # (3.0 - 2.7) / 3.0 * 100 = ровно 10%. Во float 2.7 не точен,
        # в Decimal из целых нанотонов — точно 10, порог >= проходит.
        service = make_service(self.source_with(2_700_000_000, 3_000_000_000), storage)
        deals = service.find_new_deals(saved_filter(storage))
        assert len(deals) == 1
        assert deals[0].difference_percent == Decimal("10")
        assert deals[0].difference_text == "10"

    def test_just_below_threshold_fails(self, storage: FilterStorage) -> None:
        service = make_service(self.source_with(2_700_000_001, 3_000_000_000), storage)
        assert service.find_new_deals(saved_filter(storage)) == []


class TestSelectionDuplicates:
    def test_duplicate_gift_not_compared_with_itself(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(marketplace="MRKT", external_id="dup-mrkt", number=1,
                     price_nano=8 * TON),
            make_lot(marketplace="THERMOS", external_id="dup-thermos", number=1,
                     price_nano=9 * TON),
            make_lot(marketplace="MRKT", external_id="other", number=2,
                     price_nano=10 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        deals = service.find_new_deals(saved_filter(storage))
        assert len(deals) == 1
        assert deals[0].subject.external_id == "dup-mrkt"
        # Следующий — другой подарок за 10, а не копия того же за 9.
        assert deals[0].next_lot.external_id == "other"
        assert deals[0].next_lot.price_nano == 10 * TON

    def test_only_duplicates_no_deal(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(marketplace="MRKT", external_id="dup-mrkt", number=1,
                     price_nano=8 * TON),
            make_lot(marketplace="THERMOS", external_id="dup-thermos", number=1,
                     price_nano=9 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        assert service.find_new_deals(saved_filter(storage)) == []


class TestSelectionSeen:
    def mutable_source(self, subject_price: int) -> PagedSource:
        lots = [
            make_lot(marketplace="MRKT", external_id="x", number=1,
                     price_nano=subject_price),
            make_lot(marketplace="MRKT", external_id="y", number=2,
                     price_nano=20 * TON),
        ]
        return PagedSource(pages=[lots], pages_total=1)

    def set_subject_price(self, source: PagedSource, price_nano: int) -> None:
        source.pages[0][0] = make_lot(
            marketplace="MRKT", external_id="x", number=1, price_nano=price_nano
        )

    def test_repeat_not_reported_twice(self, storage: FilterStorage) -> None:
        source = self.mutable_source(10 * TON)
        service = make_service(source, storage)
        saved = saved_filter(storage)
        deals = service.find_new_deals(saved)
        assert len(deals) == 1
        # Фиксация происходит явно после доставки, а не при поиске кандидатов.
        service.commit_deals(deals)
        assert service.find_new_deals(saved) == []
        assert storage.is_new_lot("MRKT", "x", 10 * TON) is False

    def test_price_drop_is_new_event_and_rise_is_not(self, storage: FilterStorage) -> None:
        source = self.mutable_source(10 * TON)
        service = make_service(source, storage)
        saved = saved_filter(storage)
        first = service.find_new_deals(saved)
        assert len(first) == 1
        service.commit_deals(first)

        self.set_subject_price(source, 8 * TON)  # снижение — новое событие
        deals = service.find_new_deals(saved)
        assert len(deals) == 1
        assert deals[0].subject.price_nano == 8 * TON
        service.commit_deals(deals)

        self.set_subject_price(source, 9 * TON)  # выше уже замеченной низкой — повтор
        assert service.find_new_deals(saved) == []


class TestCheckCommand:
    def setup_service(self, storage: FilterStorage) -> tuple[FilterService, PagedSource]:
        lots = [
            make_lot(external_id="a", number=1, price_nano=8 * TON),
            make_lot(external_id="b", number=2, price_nano=10 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        assert "сохранён" in service.add_filter("Xmas Stocking; модель=Snow")
        return service, source

    def test_check_shows_new_then_nothing(self, storage: FilterStorage) -> None:
        service, _source = self.setup_service(storage)
        first = service.check_filters("")
        assert "найдено новых выгодных лотов: 1" in first
        assert "Xmas Stocking" in first
        assert "8 TON" in first
        assert "разница 20%" in first
        assert DEAL_DISCLAIMER in first
        # Имитируем успешную доставку первого ответа.
        service.commit_deals(first.included_deals(first.text))

        second = service.check_filters("")
        assert "новых выгодных лотов не найдено" in second
        assert DEAL_DISCLAIMER in second

    def test_check_by_id_and_missing(self, storage: FilterStorage) -> None:
        service, _source = self.setup_service(storage)
        by_id = service.check_filters("1")
        assert "ID=1" in by_id
        assert "найдено новых" in by_id
        missing = service.check_filters("999")
        assert "ID=999" in missing
        assert "нет" in missing

    def test_check_deduplicates_same_lot_across_filters(self, storage: FilterStorage) -> None:
        lots = [
            make_lot(external_id="a", number=1, price_nano=8 * TON),
            make_lot(external_id="b", number=2, price_nano=10 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        assert "сохранён" in service.add_filter("Xmas Stocking")
        assert "сохранён" in service.add_filter("Xmas Stocking")
        result = service.check_filters("")
        assert len(result.deals) == 1
        assert result.text.count("• Xmas Stocking #1") == 1

    def test_check_no_filters(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.check_filters("")
        assert "проверять нечего" in text
        assert DEAL_DISCLAIMER in text


class TestRouterFilters:
    def make_router(self, storage: FilterStorage, owner_id: str = "424242") -> MessageRouter:
        source = plain_source()
        return MessageRouter(
            access=AccessPolicy(owner_id),
            gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
            filter_service=make_service(source, storage),
        )

    def test_add_filters_delete_via_router(self, storage: FilterStorage) -> None:
        router = self.make_router(storage)
        added = router.handle_message("/add Xmas Stocking; модель=Snow; разница=15", 424242)
        assert "ID=1" in added
        listed = router.handle_message("/filters", 424242)
        assert "Xmas Stocking" in listed
        assert "15%" in listed
        deleted = router.handle_message("/delete 1", 424242)
        assert "удалён" in deleted
        assert storage.count_filters() == 0

    def test_filters_closed_for_foreign(self, storage: FilterStorage) -> None:
        router = self.make_router(storage)
        assert router.handle_message("/add Xmas Stocking", 7) == DENIAL_TEXT
        assert router.handle_message("/filters", 7) == DENIAL_TEXT
        assert storage.count_filters() == 0

    def test_filters_closed_in_setup_mode(self, storage: FilterStorage) -> None:
        router = self.make_router(storage, owner_id="")
        assert router.handle_message("/add Xmas Stocking", 7) == SETUP_HINT_TEXT
        assert storage.count_filters() == 0

    def test_router_without_filter_service_degrades_gracefully(self) -> None:
        source = plain_source()
        router = MessageRouter(
            access=AccessPolicy("1"),
            gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
        )
        assert router.handle_message("/add Xmas Stocking", 1) == FILTERS_UNAVAILABLE_TEXT
        assert router.handle_message("/filters", 1) == FILTERS_UNAVAILABLE_TEXT
        assert router.handle_message("/check", 1) == FILTERS_UNAVAILABLE_TEXT


class TestCheckOptionalArg:
    def test_check_bad_id_format(self, storage: FilterStorage) -> None:
        service = make_service(plain_source(), storage)
        text = service.check_filters("abc")
        assert "ID" in text


class TestCheckSourceErrorIsolation:
    """Ошибка источника на одном фильтре не выбрасывает находки других (/check).

    Правка по независимой проверке PR №8: SourceError ловится отдельно для
    каждого фильтра внутри цикла — иначе уже найденные и отмеченные в базе
    лоты первого фильтра терялись из ответа при ошибке на втором.
    """

    def test_total_failure_is_not_reported_as_no_new_lots(
        self, storage: FilterStorage
    ) -> None:
        source = plain_source()
        source.search_error = SourceNetworkError("вся сеть недоступна")
        service = make_service(source, storage)
        saved_filter(storage)
        text = service.check_filters("")
        assert "Не удалось проверить ни один фильтр" in text
        assert "новых выгодных лотов не найдено" not in text

    def make_service_two_filters(self, storage: FilterStorage) -> FilterService:
        lots = [
            make_lot(external_id="a", number=1, price_nano=8 * TON),
            make_lot(external_id="b", number=2, price_nano=10 * TON),
        ]

        class FailForLolPop(PagedSource):
            def search_lots(self, filters: SearchFilters) -> SearchResult:
                if filters.collection == "Lol Pop":
                    self.search_calls.append(filters)
                    raise SourceNetworkError("сбой сети для теста")
                return super().search_lots(filters)

        service = make_service(FailForLolPop(pages=[lots], pages_total=1), storage)
        assert "сохранён" in service.add_filter("Xmas Stocking")  # ID=1, работает
        assert "сохранён" in service.add_filter("Lol Pop")        # ID=2,.source падает
        return service

    def test_second_filter_error_keeps_first_filter_deals(
        self, storage: FilterStorage
    ) -> None:
        service = self.make_service_two_filters(storage)

        text = service.check_filters("")

        # Находка первого фильтра в ответе есть, несмотря на ошибку второго.
        assert "ID=1" in text
        assert "найдено новых: 1" in text
        assert "8 TON" in text
        # Ошибка второго фильтра показана отдельно, сам /check не упал.
        assert "ID=2" in text
        assert "не удалось проверить" in text
        assert "Не удалось связаться с Thermos" in text
        assert DEAL_DISCLAIMER in text
        # Имитируем доставку ответа: только показанные лоты фиксируются.
        service.commit_deals(text.included_deals(text.text))
        # Лот первого фильтра отмечен в базе: повторно он не покажется.
        assert storage.is_new_lot("MRKT", "a", 8 * TON) is False
        again = service.check_filters("")
        assert "новых выгодных лотов нет" in again

    def test_single_failing_filter_shown_without_crash(
        self, storage: FilterStorage
    ) -> None:
        service = self.make_service_two_filters(storage)

        text = service.check_filters("2")

        assert "ID=2" in text
        assert "не удалось проверить" in text
        assert "Не удалось связаться с Thermos" in text
        assert DEAL_DISCLAIMER in text


class TestCheckDelivery:
    """К-03: обрезка и ошибка Telegram не теряют непоказанные лоты."""

    @staticmethod
    def make_router(source: PagedSource, service: FilterService) -> MessageRouter:
        return MessageRouter(
            access=AccessPolicy("424242"),
            gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
            filter_service=service,
        )

    def test_long_output_marks_only_complete_lines_after_delivery(
        self, storage: FilterStorage
    ) -> None:
        collection = "Очень длинное название коллекции подарков " * 12
        lots: list[Lot] = []
        for index in range(35):
            model = f"Model {index:02d}"
            lots.extend(
                [
                    make_lot(
                        external_id=f"subject-{index}",
                        number=index * 2 + 1,
                        collection=collection,
                        model=model,
                        price_nano=5 * TON,
                    ),
                    make_lot(
                        external_id=f"next-{index}",
                        number=index * 2 + 2,
                        collection=collection,
                        model=model,
                        price_nano=10 * TON,
                    ),
                ]
            )
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        saved_filter(storage, collection=collection)
        router = self.make_router(source, service)

        # Поиск сам по себе ничего не записывает, даже если текст обрезан.
        pending = service.check_filters("")
        assert len(pending.deals) == 35
        reply = router.handle_message_reply("/check", 424242)
        assert len(reply.text) <= 4096
        assert reply.on_delivered is not None
        assert storage.count_seen_lots() == 0
        # Это отдельный preview reply, а не доставка: закрыть его владения,
        # чтобы следующий настоящий /check мог снова отобрать те же лоты.
        reply.finish()

        # Настоящий handlers.py вызывает delivery callback после answer().
        message = StubMessage("/check", user_id=424242)
        asyncio.run(handle_message(message, router))
        text = message.replies[0]
        included = pending.included_deals(text)
        assert 0 < len(included) < len(pending.deals)
        included_ids = {deal.subject.external_id for deal in included}
        omitted_ids = {
            deal.subject.external_id
            for deal in pending.deals
            if deal.subject.external_id not in included_ids
        }
        assert storage.count_seen_lots() == len(included)

        # Непоказанные лоты остаются новыми и находятся при повторном /check.
        second = service.check_filters("")
        second_ids = {deal.subject.external_id for deal in second.deals}
        assert omitted_ids <= second_ids

    def test_send_error_does_not_mark_lots_and_next_check_finds_them(
        self, storage: FilterStorage
    ) -> None:
        lots = [
            make_lot(external_id="a", number=1, price_nano=8 * TON),
            make_lot(external_id="b", number=2, price_nano=10 * TON),
        ]
        source = PagedSource(pages=[lots], pages_total=1)
        service = make_service(source, storage)
        saved_filter(storage)
        router = self.make_router(source, service)

        class FailingMessage(StubMessage):
            async def answer(self, text: str, **kwargs) -> None:
                raise RuntimeError("Telegram недоступен для теста")

        with pytest.raises(RuntimeError, match="Telegram недоступен"):
            asyncio.run(handle_message(FailingMessage("/check", 424242), router))
        assert storage.count_seen_lots() == 0
        # Недоставленный лот ещё кандидат, а не потерян.
        assert len(service.check_filters("").deals) == 1

        delivered = StubMessage("/check", user_id=424242)
        asyncio.run(handle_message(delivered, router))
        assert len(delivered.replies) == 1
        assert storage.count_seen_lots() == 1
        assert service.check_filters("").deals == ()
