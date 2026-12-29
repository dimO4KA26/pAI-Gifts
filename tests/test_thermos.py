"""Тесты источника Thermos на сохранённых образцах настоящих ответов.

Без сети и без личных данных: ответы подменяются (httpx.MockTransport),
часы и sleep поддельные (паузы и повторы проверяются мгновенно).
"""

from __future__ import annotations

import httpx
import pytest

from bot.sources import (
    Attribute,
    Ordering,
    SearchFilters,
    SourceConfigError,
    SourceHTTPError,
    SourceNetworkError,
    SourceParseError,
)
from tests.conftest import FakeClock, json_response, load_sample, make_source


# ---------------------------------------------------------------------------
# Успех для всех 5 методов
# ---------------------------------------------------------------------------


class TestSearchLots:
    def test_success(self) -> None:
        source, recording, _ = make_source(
            [json_response(load_sample("search_price_asc.json"))]
        )
        result = source.search_lots(SearchFilters(per_page=10))

        assert result.count == 4
        assert result.page == 1
        assert result.pages == 1
        assert len(result.items) == 4

        lot = next(l for l in result.items if l.external_id.startswith("00b30f08"))
        assert lot.marketplace == "THERMOS"
        assert lot.collection == "Desk Calendar"
        assert lot.price_nano == 7_650_000_000
        assert type(lot.price_nano) is int
        assert lot.model == Attribute(name="Desk Calendar", rarity_per_mille=25)
        assert lot.backdrop == Attribute(name="Onyx Black", rarity_per_mille=20)
        assert lot.symbol == Attribute(name="Snowflake", rarity_per_mille=5)
        assert lot.number == 151633
        assert lot.address is None  # address может быть null — это адрес NFT

        request = recording.requests[0]
        assert request.method == "POST"
        assert request.url.path == "/api/v1/gifts"

    def test_price_asc_resorted_locally_across_markets(self) -> None:
        """API не гарантирует строгий порядок по цене между маркетами.

        В образце (по мотивам живого ответа) лот THERMOS за 7.7826 TON идёт
        ПОСЛЕ лотов MRKT за 8.1396 и 8.1717 TON. Источник обязан пересортировать.
        """
        source, _, _ = make_source(
            [json_response(load_sample("search_price_asc.json"))]
        )
        result = source.search_lots(SearchFilters(ordering=Ordering.PRICE_ASC))

        prices = [lot.price_nano for lot in result.items]
        assert prices == sorted(prices)
        assert prices == [
            7_650_000_000,
            7_782_600_000,
            8_139_600_000,
            8_171_700_000,
        ]
        # Дешёвый лот THERMOS поднялся выше лотов MRKT.
        assert result.items[1].marketplace == "THERMOS"
        assert result.items[2].marketplace == "MRKT"

    def test_without_ordering_keeps_api_order(self) -> None:
        source, _, _ = make_source(
            [json_response(load_sample("search_price_asc.json"))]
        )
        result = source.search_lots(SearchFilters())
        prices = [lot.price_nano for lot in result.items]
        assert prices != sorted(prices)  # порядок API сохранён как есть

    def test_empty_response(self) -> None:
        source, _, _ = make_source([json_response(load_sample("search_empty.json"))])
        result = source.search_lots(SearchFilters(ordering=Ordering.PRICE_ASC))
        assert result.items == []
        assert result.count == 0

    def test_lot_with_fraction_price_raises(self) -> None:
        data = load_sample("search_price_asc.json")
        data["items"][0]["price"] = "7.65"
        source, _, _ = make_source([json_response(data)])
        with pytest.raises(SourceParseError, match="нанотон"):
            source.search_lots(SearchFilters())

    def test_lot_with_garbage_price_raises(self) -> None:
        data = load_sample("search_price_asc.json")
        data["items"][0]["price"] = "12abc"
        source, _, _ = make_source([json_response(data)])
        with pytest.raises(SourceParseError):
            source.search_lots(SearchFilters())

    def test_price_range_requires_both_bounds(self) -> None:
        source, _, _ = make_source([json_response(load_sample("search_empty.json"))])
        with pytest.raises(SourceConfigError):
            source.search_lots(SearchFilters(price_min=1_000_000_000))

    def test_price_range_sent_as_strings(self) -> None:
        import json as json_module

        source, recording, _ = make_source(
            [json_response(load_sample("search_empty.json"))]
        )
        source.search_lots(
            SearchFilters(price_min=1_000_000_000, price_max=2_000_000_000)
        )
        body = json_module.loads(recording.requests[0].content)
        assert body["price_range"] == {"min": "1000000000", "max": "2000000000"}


class TestGetLot:
    def test_success(self) -> None:
        source, recording, _ = make_source(
            [json_response(load_sample("gift_detail.json"))]
        )
        lot = source.get_lot("MRKT", "81b51619-2f4a-4cde-9f10-4b0b6a9f5c02")

        assert lot.marketplace == "MRKT"
        assert lot.collection == "Lol Pop"
        assert lot.price_nano == 8_139_600_000
        assert type(lot.price_nano) is int
        assert lot.address is None

        request = recording.requests[0]
        assert request.method == "GET"
        assert (
            request.url.path
            == "/api/v1/gifts/MRKT/81b51619-2f4a-4cde-9f10-4b0b6a9f5c02"
        )

    def test_missing_gift_object_raises(self) -> None:
        source, _, _ = make_source([json_response({"metadata": {}})])
        with pytest.raises(SourceParseError, match="gift"):
            source.get_lot("MRKT", "x")


class TestListCollections:
    def test_success(self) -> None:
        source, recording, _ = make_source(
            [json_response(load_sample("collections.json"))]
        )
        collections = source.list_collections()
        assert [c.name for c in collections] == [
            "Desk Calendar",
            "Lol Pop",
            "Ice Cream",
        ]
        assert collections[1].gifts_count == 500000
        assert recording.requests[0].url.path == "/api/v1/collections"


class TestCollectionAttributes:
    def test_success(self) -> None:
        source, recording, _ = make_source(
            [json_response(load_sample("collection_attributes.json"))]
        )
        attrs = source.get_collection_attributes("Lol Pop")
        assert attrs.name == "Lol Pop"
        assert Attribute(name="Lol Pop", rarity_per_mille=30) in attrs.models
        assert Attribute(name="Pure Gold", rarity_per_mille=10) in attrs.backdrops
        assert Attribute(name="Star", rarity_per_mille=8) in attrs.symbols
        # Имя коллекции с пробелом закодировано в пути (проверяем «сырой» путь).
        assert recording.requests[0].url.raw_path == b"/api/v1/collections/Lol%20Pop"


class TestBestBuyOrder:
    def test_success_with_top(self) -> None:
        import json as json_module

        source, recording, _ = make_source(
            [json_response(load_sample("bid_orders_top.json"))]
        )
        result = source.get_best_buy_order(
            "Lol Pop", model="Lol Pop", markets=["MRKT", "THERMOS"], depth=3
        )
        assert result.top is not None
        assert result.top.price_nano == 7_500_000_000
        assert type(result.top.price_nano) is int
        assert [lvl.price_nano for lvl in result.levels] == [
            7_500_000_000,
            7_400_000_000,
            7_250_000_000,
        ]

        request = recording.requests[0]
        assert request.url.path == "/api/v1/bid-orders/top"
        body = json_module.loads(request.content)
        assert body["gift"] == {"collection": "Lol Pop", "model": "Lol Pop"}
        assert body["depth"] == 3
        assert body["markets"] == ["MRKT", "THERMOS"]

    def test_no_top_field(self) -> None:
        """Поле top необязательное: при пустом списке заявок его может не быть."""
        source, _, _ = make_source(
            [json_response(load_sample("bid_orders_no_top.json"))]
        )
        result = source.get_best_buy_order("Lol Pop")
        assert result.top is None
        assert result.levels == []

    def test_depth_out_of_range(self) -> None:
        source, _, _ = make_source([json_response({"levels": []})])
        with pytest.raises(SourceConfigError):
            source.get_best_buy_order("Lol Pop", depth=11)
        with pytest.raises(SourceConfigError):
            source.get_best_buy_order("Lol Pop", depth=0)

    def test_missing_levels_raises(self) -> None:
        source, _, _ = make_source([json_response({"top": {"price": "1"}})])
        with pytest.raises(SourceParseError, match="levels"):
            source.get_best_buy_order("Lol Pop")


# ---------------------------------------------------------------------------
# Надёжность: ошибки, повторы, Retry-After, формат
# ---------------------------------------------------------------------------


class TestErrors:
    def test_server_error_5xx_raises_after_retries(self) -> None:
        source, recording, _ = make_source(
            [httpx.Response(500, text="internal error")], max_retries=2
        )
        with pytest.raises(SourceHTTPError) as exc_info:
            source.list_collections()
        assert exc_info.value.status == 500
        # 1 запрос + 2 повтора.
        assert len(recording.requests) == 3

    def test_5xx_then_success_recovers(self) -> None:
        source, recording, _ = make_source(
            [
                httpx.Response(502, text="bad gateway"),
                json_response(load_sample("collections.json")),
            ],
            max_retries=2,
        )
        collections = source.list_collections()
        assert len(collections) == 3
        assert len(recording.requests) == 2

    def test_429_respects_retry_after_and_retry_limit(self) -> None:
        clock = FakeClock()
        source, recording, _ = make_source(
            [httpx.Response(429, text="too many", headers={"Retry-After": "7"})],
            clock=clock,
            max_retries=2,
        )
        with pytest.raises(SourceHTTPError) as exc_info:
            source.list_collections()
        assert exc_info.value.status == 429
        assert len(recording.requests) == 3  # 1 запрос + 2 повтора — лимит
        # Перед каждым повтором пауза не меньше Retry-After = 7 секунд.
        assert len(clock.sleeps) == 2
        assert all(pause >= 7.0 for pause in clock.sleeps)

    def test_429_then_success(self) -> None:
        source, recording, _ = make_source(
            [
                httpx.Response(429, text="too many", headers={"Retry-After": "2"}),
                json_response(load_sample("collections.json")),
            ],
        )
        collections = source.list_collections()
        assert len(collections) == 3
        assert len(recording.requests) == 2

    def test_permanent_4xx_not_retried(self) -> None:
        source, recording, _ = make_source(
            [httpx.Response(404, text="not found")], max_retries=3
        )
        with pytest.raises(SourceHTTPError) as exc_info:
            source.get_lot("MRKT", "missing")
        assert exc_info.value.status == 404
        assert len(recording.requests) == 1  # без повторов

    def test_network_error_retried_then_raises(self) -> None:
        def fail(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("connection reset", request=request)

        source, recording, _ = make_source([fail], max_retries=2)
        with pytest.raises(SourceNetworkError):
            source.list_collections()
        assert len(recording.requests) == 3

    def test_timeout_retried_then_success(self) -> None:
        def timeout(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        source, recording, _ = make_source(
            [timeout, json_response(load_sample("collections.json"))],
            max_retries=2,
        )
        collections = source.list_collections()
        assert len(collections) == 3
        assert len(recording.requests) == 2


class TestInvalidFormat:
    def test_not_json_raises(self) -> None:
        source, _, _ = make_source([httpx.Response(200, text="<html>оно упало</html>")])
        with pytest.raises(SourceParseError, match="JSON"):
            source.search_lots(SearchFilters())

    def test_missing_items_raises(self) -> None:
        source, _, _ = make_source([json_response({"count": 0})])
        with pytest.raises(SourceParseError, match="items"):
            source.search_lots(SearchFilters())

    def test_items_not_list_raises(self) -> None:
        source, _, _ = make_source([json_response({"items": "oops", "count": 0})])
        with pytest.raises(SourceParseError):
            source.search_lots(SearchFilters())

    def test_lot_without_marketplace_raises(self) -> None:
        data = load_sample("search_price_asc.json")
        del data["items"][0]["marketplace"]
        source, _, _ = make_source([json_response(data)])
        with pytest.raises(SourceParseError, match="marketplace"):
            source.search_lots(SearchFilters())

    def test_collections_unexpected_shape_raises(self) -> None:
        source, _, _ = make_source([json_response({"unexpected": True})])
        with pytest.raises(SourceParseError):
            source.list_collections()


# ---------------------------------------------------------------------------
# Кэш коллекций и атрибутов
# ---------------------------------------------------------------------------


class TestCache:
    def test_collections_cached_within_ttl(self) -> None:
        clock = FakeClock()
        source, recording, _ = make_source(
            [json_response(load_sample("collections.json"))],
            clock=clock,
            collections_cache_ttl=300.0,
        )
        first = source.list_collections()
        second = source.list_collections()
        assert first == second
        assert len(recording.requests) == 1  # второй раз — из кэша

    def test_collections_cache_expires_after_ttl(self) -> None:
        clock = FakeClock()
        source, recording, _ = make_source(
            [
                json_response(load_sample("collections.json")),
                json_response(load_sample("collections.json")),
            ],
            clock=clock,
            collections_cache_ttl=300.0,
        )
        source.list_collections()
        clock.advance(301.0)
        source.list_collections()
        assert len(recording.requests) == 2  # кэш протух — новый запрос

    def test_attributes_cached_within_ttl_per_collection(self) -> None:
        clock = FakeClock()
        source, recording, _ = make_source(
            [json_response(load_sample("collection_attributes.json"))],
            clock=clock,
            attributes_cache_ttl=300.0,
        )
        first = source.get_collection_attributes("Lol Pop")
        second = source.get_collection_attributes("Lol Pop")
        assert first == second
        assert len(recording.requests) == 1

    def test_attributes_cache_expires_after_ttl(self) -> None:
        clock = FakeClock()
        source, recording, _ = make_source(
            [
                json_response(load_sample("collection_attributes.json")),
                json_response(load_sample("collection_attributes.json")),
            ],
            clock=clock,
            attributes_cache_ttl=300.0,
        )
        source.get_collection_attributes("Lol Pop")
        clock.advance(301.0)
        source.get_collection_attributes("Lol Pop")
        assert len(recording.requests) == 2

    def test_clear_cache(self) -> None:
        source, recording, _ = make_source(
            [
                json_response(load_sample("collections.json")),
                json_response(load_sample("collections.json")),
            ]
        )
        source.list_collections()
        source.clear_cache()
        source.list_collections()
        assert len(recording.requests) == 2


# ---------------------------------------------------------------------------
# Пауза >= 1 секунды между запросами
# ---------------------------------------------------------------------------


class TestPause:
    def test_pause_at_least_one_second_between_requests(self) -> None:
        clock = FakeClock()
        source, recording, _ = make_source(
            [
                json_response(load_sample("search_empty.json")),
                json_response(load_sample("search_empty.json")),
            ],
            clock=clock,
        )
        started: list[float] = []
        original_handler = recording.handler

        def timed_handler(request: httpx.Request) -> httpx.Response:
            started.append(clock.now)
            return original_handler(request)

        source._client = httpx.Client(transport=httpx.MockTransport(timed_handler))
        source.search_lots(SearchFilters())
        source.search_lots(SearchFilters())

        assert len(started) == 2
        assert started[1] - started[0] >= 1.0
        assert any(pause > 0 for pause in clock.sleeps)

    def test_first_request_without_pause(self) -> None:
        clock = FakeClock()
        source, _, _ = make_source(
            [json_response(load_sample("search_empty.json"))], clock=clock
        )
        source.search_lots(SearchFilters())
        assert clock.sleeps == []

    def test_no_extra_pause_if_enough_time_passed(self) -> None:
        clock = FakeClock()
        source, _, _ = make_source(
            [
                json_response(load_sample("search_empty.json")),
                json_response(load_sample("search_empty.json")),
            ],
            clock=clock,
        )
        source.search_lots(SearchFilters())
        clock.advance(5.0)  # прошло больше секунды «настоящего» времени
        source.search_lots(SearchFilters())
        assert clock.sleeps == []

    def test_pause_configurable(self) -> None:
        clock = FakeClock()
        source, _, _ = make_source(
            [
                json_response(load_sample("search_empty.json")),
                json_response(load_sample("search_empty.json")),
            ],
            clock=clock,
            min_pause_seconds=2.5,
        )
        source.search_lots(SearchFilters())
        source.search_lots(SearchFilters())
        assert clock.sleeps and clock.sleeps[0] >= 2.5


# ---------------------------------------------------------------------------
# X-Auth-Key только из настроек
# ---------------------------------------------------------------------------


class TestAuthKey:
    def test_no_auth_key_by_default(self) -> None:
        source, recording, _ = make_source(
            [json_response(load_sample("search_empty.json"))]
        )
        source.search_lots(SearchFilters())
        assert "X-Auth-Key" not in recording.requests[0].headers

    def test_auth_key_sent_when_configured(self) -> None:
        source, recording, _ = make_source(
            [json_response(load_sample("search_empty.json"))],
            auth_key="test-key-not-real",
        )
        source.search_lots(SearchFilters())
        assert recording.requests[0].headers["X-Auth-Key"] == "test-key-not-real"
