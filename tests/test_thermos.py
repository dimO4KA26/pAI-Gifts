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

    def test_price_min_greater_than_max_rejected(self) -> None:
        source, _, _ = make_source([json_response(load_sample("search_empty.json"))])
        with pytest.raises(SourceConfigError):
            source.search_lots(
                SearchFilters(price_min=2_000_000_000, price_max=1_000_000_000)
            )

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


class TestPaginationValidation:
    def test_page_and_per_page_are_validated_before_http(self):
        source, recording, _ = make_source(
            [json_response(load_sample("search_empty.json"))]
        )
        invalid = [
            SearchFilters(page=0),
            SearchFilters(page=-1),
            SearchFilters(per_page=0),
            SearchFilters(per_page=21),
            SearchFilters(page=True),
            SearchFilters(per_page=1.5),
        ]
        for filters in invalid:
            with pytest.raises(SourceConfigError):
                source.search_lots(filters)
        assert recording.requests == []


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
        """Живая форма элемента: name, image_url, stats {count, floor}, id."""
        source, recording, _ = make_source(
            [json_response(load_sample("collections.json"))]
        )
        collections = source.list_collections()
        assert [c.name for c in collections] == [
            "Evil Eye",
            "Tama Gadget",
            "Lol Pop",
        ]
        evil_eye = collections[0]
        # thumbnail_url берётся из image_url, gifts_count — из stats.count.
        assert evil_eye.thumbnail_url == "https://cdn.example/collections/evil-eye.png"
        assert evil_eye.gifts_count == 1758
        # floor_nano — строго из строки stats.floor, целыми нанотонами.
        assert evil_eye.floor_nano == 15_000_000_000
        assert type(evil_eye.floor_nano) is int
        assert recording.requests[0].url.path == "/api/v1/collections"

    def test_garbage_floor_raises(self) -> None:
        data = load_sample("collections.json")
        data[0]["stats"]["floor"] = "15.5"
        source, _, _ = make_source([json_response(data)])
        with pytest.raises(SourceParseError, match="floor"):
            source.list_collections()


class TestCollectionAttributes:
    def test_success(self) -> None:
        """Живая форма: {"collection": {...}, "attributes": {models, backdrops, symbols}}."""
        source, recording, _ = make_source(
            [json_response(load_sample("collection_attributes.json"))]
        )
        attrs = source.get_collection_attributes("Tama Gadget")
        assert attrs.name == "Tama Gadget"
        assert Attribute(
            name="Icy Zebra",
            rarity_per_mille=11,
            image_url="https://cdn.example/models/icy-zebra.png",
            count=34,
            floor_nano=8_465_999_999,
        ) in attrs.models
        assert Attribute(
            name="Vivid Sky",
            rarity_per_mille=15,
            image_url="https://cdn.example/models/vivid-sky.png",
            count=52,
            floor_nano=7_850_100_000,
        ) in attrs.models
        assert Attribute(
            name="Pacific Cyan",
            rarity_per_mille=10,
            count=29,
            floor_nano=8_000_000_000,
            center_color=5947046,
            edge_color=4036026,
            pattern_color=156813,
            text_color=11988991,
        ) in attrs.backdrops
        assert Attribute(
            name="Bascinet",
            rarity_per_mille=4,
            image_url="https://cdn.example/symbols/bascinet.png",
            count=19,
            floor_nano=9_000_000_000,
        ) in attrs.symbols
        # floor — строго целые нанотоны (int), никаких float.
        assert type(attrs.models[0].floor_nano) is int
        assert type(attrs.backdrops[0].floor_nano) is int
        # Имя коллекции с пробелом закодировано в пути (проверяем «сырой» путь).
        assert (
            recording.requests[0].url.raw_path
            == b"/api/v1/collections/Tama%20Gadget"
        )

    def test_broken_optional_fields_become_none_without_crashing(self) -> None:
        """Все дополнительные поля необязательны: битое/отсутствующее — None."""
        data = load_sample("collection_attributes.json")
        data["attributes"]["models"][0]["image_url"] = "http://cdn.example/zebra.png"
        data["attributes"]["models"][0]["rarity_per_mille"] = "abc"
        data["attributes"]["models"][0]["stats"] = {"count": "abc", "floor": "7.65"}
        del data["attributes"]["models"][1]["stats"]
        data["attributes"]["backdrops"][0]["center_color"] = 0x1_000_000
        data["attributes"]["backdrops"][0]["edge_color"] = "red"
        data["attributes"]["backdrops"][0]["pattern_color"] = 12.5
        data["attributes"]["backdrops"][0]["stats"]["floor"] = 8000000000.5
        source, _, _ = make_source([json_response(data)])
        attrs = source.get_collection_attributes("Tama Gadget")

        broken_model = attrs.models[0]
        assert broken_model.name == "Icy Zebra"
        assert broken_model.image_url is None  # http — не валидный https
        assert broken_model.rarity_per_mille is None
        assert broken_model.count is None
        assert broken_model.floor_nano is None  # дробь — не целые нанотоны

        missing_stats = attrs.models[1]
        assert missing_stats.count is None
        assert missing_stats.floor_nano is None

        broken_backdrop = attrs.backdrops[0]
        assert broken_backdrop.center_color is None  # вне 0..0xFFFFFF
        assert broken_backdrop.edge_color is None
        assert broken_backdrop.pattern_color is None
        assert broken_backdrop.floor_nano is None
        assert broken_backdrop.text_color == 11988991  # валидное поле сохранилось

    def test_missing_attributes_object_raises(self) -> None:
        """Если объекта attributes нет — ошибка формата, а не пустые списки молча."""
        data = load_sample("collection_attributes.json")
        del data["attributes"]
        source, _, _ = make_source([json_response(data)])
        with pytest.raises(SourceParseError, match="attributes"):
            source.get_collection_attributes("Tama Gadget")

    def test_attributes_not_dict_raises(self) -> None:
        data = load_sample("collection_attributes.json")
        data["attributes"] = []
        source, _, _ = make_source([json_response(data)])
        with pytest.raises(SourceParseError, match="attributes"):
            source.get_collection_attributes("Tama Gadget")


class TestBestBuyOrder:
    def test_success_with_top(self) -> None:
        """Живая форма ответа: top с marketplace/collection/price/price_min/...,
        levels с price/orders/available/marketplaces (поля quantity в API нет)."""
        import json as json_module

        source, recording, _ = make_source(
            [json_response(load_sample("bid_orders_top.json"))]
        )
        result = source.get_best_buy_order(
            "Tama Gadget", model="Vivid Sky", markets=["MRKT", "THERMOS"], depth=3
        )
        assert result.top is not None
        assert result.top.price_nano == 7_850_100_000
        assert type(result.top.price_nano) is int
        assert result.top.marketplace == "MRKT"
        assert result.top.collection == "Tama Gadget"
        assert result.top.external_id == "9a48b2e5-461a-497d-a10d-242c0cb8b432"
        assert result.top.price_min_nano == 500_000_000
        assert result.top.available == 9
        assert result.top.is_transferable is True
        assert result.top.created_at == "2026-12-29T10:36:21.626454Z"
        assert result.top.expires_at == "2027-01-05T10:36:21.626454Z"
        # В живом ответе top пришёл БЕЗ model/backdrop/symbol — значит,
        # это заявка на всю коллекцию (важно для сравнения цен в задаче 5).
        assert result.top.model is None
        assert result.top.backdrop is None
        assert result.top.symbol is None

        assert [lvl.price_nano for lvl in result.levels] == [
            7_850_100_000,
            7_826_600_000,
            7_810_000_000,
        ]
        first_level = result.levels[0]
        assert first_level.orders == 1
        assert first_level.available == 9
        assert first_level.marketplaces == ["MRKT"]
        assert result.levels[1].available == 63

        request = recording.requests[0]
        assert request.url.path == "/api/v1/bid-orders/top"
        body = json_module.loads(request.content)
        assert body["gift"] == {"collection": "Tama Gadget", "model": "Vivid Sky"}
        assert body["depth"] == 3
        assert body["markets"] == ["MRKT", "THERMOS"]

    def test_top_with_model_is_kept(self) -> None:
        """Если top пришёл с моделью — поле сохраняется (заявка на конкретную модель)."""
        data = load_sample("bid_orders_top.json")
        data["top"]["model"] = "Vivid Sky"
        source, _, _ = make_source([json_response(data)])
        result = source.get_best_buy_order("Tama Gadget", model="Vivid Sky")
        assert result.top is not None
        assert result.top.model == "Vivid Sky"

    def test_no_top_field(self) -> None:
        """Поле top необязательное: при пустом списке заявок его может не быть."""
        source, _, _ = make_source(
            [json_response(load_sample("bid_orders_no_top.json"))]
        )
        result = source.get_best_buy_order("Tama Gadget")
        assert result.top is None
        assert result.levels == []

    def test_depth_out_of_range(self) -> None:
        source, _, _ = make_source([json_response({"levels": []})])
        with pytest.raises(SourceConfigError):
            source.get_best_buy_order("Tama Gadget", depth=11)
        with pytest.raises(SourceConfigError):
            source.get_best_buy_order("Tama Gadget", depth=0)

    def test_depth_bool_rejected(self) -> None:
        """True/False — не допустимая глубина, хотя в Python bool «похож» на int."""
        source, _, _ = make_source([json_response({"levels": []})])
        with pytest.raises(SourceConfigError):
            source.get_best_buy_order("Tama Gadget", depth=True)

    def test_depth_non_int_rejected(self) -> None:
        source, _, _ = make_source([json_response({"levels": []})])
        with pytest.raises(SourceConfigError):
            source.get_best_buy_order("Tama Gadget", depth=1.5)  # type: ignore[arg-type]

    def test_missing_levels_raises(self) -> None:
        source, _, _ = make_source([json_response({"top": {"price": "1"}})])
        with pytest.raises(SourceParseError, match="levels"):
            source.get_best_buy_order("Tama Gadget")


# ---------------------------------------------------------------------------
# Надёжность: ошибки, повторы, Retry-After, формат
# ---------------------------------------------------------------------------


class TestErrors:
    @pytest.mark.parametrize("status", [429, 503])
    @pytest.mark.parametrize("header", ["7", "Fri, 01 Jan 2027 00:16:52 GMT"])
    def test_retry_after_on_exhausted_call_delays_next_endpoint(self, status, header):
        from datetime import datetime, timezone

        base = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
        clock = FakeClock()
        started = []

        def failed(request):
            started.append(clock.now)
            clock.advance(5)
            return httpx.Response(status, headers={"Retry-After": header})

        def success(request):
            started.append(clock.now)
            return json_response(load_sample("search_empty.json"))

        source, _, _ = make_source(
            [failed, success], clock=clock, max_retries=0,
            wall_clock=lambda: base + clock.now,
        )
        with pytest.raises(SourceHTTPError):
            source.list_collections()
        # The next filter/manual endpoint is a new call, not a retry.
        source.search_lots(SearchFilters())
        assert started == [1000, 1012]
        assert clock.sleeps == [7]

    def test_concurrent_caller_cannot_reserve_start_before_cooldown_is_known(self):
        import threading

        clock = FakeClock()
        first_started, second_waiting = threading.Event(), threading.Event()
        started, errors = [], []

        class ObservedLock:
            def __init__(self):
                self.lock = threading.RLock()

            def __enter__(self):
                if threading.current_thread().name == "caller-B":
                    second_waiting.set()
                self.lock.acquire()

            def __exit__(self, *args):
                self.lock.release()

        def failed(request):
            started.append(clock.now)
            first_started.set()
            assert second_waiting.wait(2)
            clock.advance(5)
            return httpx.Response(429, headers={"Retry-After": "7"})

        def success(request):
            started.append(clock.now)
            return json_response(load_sample("search_empty.json"))

        source, _, _ = make_source([failed, success], clock=clock, max_retries=0)
        source._request_lock = ObservedLock()

        def first():
            try:
                source.list_collections()
            except Exception as exc:
                errors.append(exc)

        def second():
            try:
                source.search_lots(SearchFilters())
            except Exception as exc:
                errors.append(exc)

        a = threading.Thread(target=first, name="caller-A")
        b = threading.Thread(target=second, name="caller-B")
        a.start()
        try:
            assert first_started.wait(2)
            b.start()
            a.join(3)
            b.join(3)
            assert not a.is_alive() and not b.is_alive()
            assert len(errors) == 1 and isinstance(errors[0], SourceHTTPError)
            assert started == [1000, 1012]
        finally:
            second_waiting.set()
            a.join(3)
            if b.ident is not None:
                b.join(3)

    def test_stop_interrupts_shared_cooldown_before_next_http(self):
        import threading
        from bot.sources.thermos import ThermosSource

        waiting = threading.Event()

        class ObservedStop(threading.Event):
            def wait(self, timeout=None):
                waiting.set()
                return super().wait(timeout)

        stop = ObservedStop()
        requests, errors = [], []

        def failed(request):
            requests.append(request)
            return httpx.Response(429, headers={"Retry-After": "300"})

        client = httpx.Client(transport=httpx.MockTransport(failed))
        source = ThermosSource(client=client, max_retries=0, stop_event=stop,
                               min_pause_seconds=0)
        with pytest.raises(SourceHTTPError):
            source.list_collections()

        def next_call():
            try:
                source.search_lots(SearchFilters())
            except Exception as exc:
                errors.append(exc)

        worker = threading.Thread(target=next_call)
        worker.start()
        try:
            assert waiting.wait(1)
            stop.set()
            worker.join(2)
            assert not worker.is_alive()
            assert len(requests) == 1
            assert len(errors) == 1 and isinstance(errors[0], SourceNetworkError)
        finally:
            stop.set()
            worker.join(2)
            client.close()

    @pytest.mark.parametrize("status", [429, 503])
    def test_http_date_wait_is_measured_at_response_receipt(self, status):
        from datetime import datetime, timezone
        from email.utils import format_datetime

        base = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
        clock = FakeClock()

        def slow_reply(request):
            clock.advance(5)
            deadline = datetime.fromtimestamp(base + 1012, timezone.utc)
            return httpx.Response(status, headers={"Retry-After": format_datetime(deadline, usegmt=True)})

        source, recording, _ = make_source(
            [slow_reply, json_response(load_sample("collections.json"))], clock=clock,
            wall_clock=lambda: base + clock.now, max_retries=1,
        )
        source.list_collections()
        assert len(recording.requests) == 2
        assert clock.sleeps == [7.0]

    @pytest.mark.parametrize("header, expected", [
        ("Fri, 01 Jan 2027 00:16:39 GMT", 1.0),  # past: normal backoff
        ("Fri, 01 Jan 2027 23:59:59 GMT", 300.0),
        ("not a date", 1.0),
    ])
    def test_http_date_past_invalid_and_capped(self, header, expected):
        from datetime import datetime, timezone

        base = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
        clock = FakeClock()
        source, _, _ = make_source(
            [httpx.Response(429, headers={"Retry-After": header}),
             json_response(load_sample("collections.json"))], clock=clock,
            wall_clock=lambda: base + clock.now,
        )
        source.list_collections()
        assert clock.sleeps == [expected]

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

    def test_retry_after_starts_when_slow_429_response_is_received(self) -> None:
        clock = FakeClock()

        def slow_429(request: httpx.Request) -> httpx.Response:
            clock.advance(5.0)
            return httpx.Response(429, text="slow", headers={"Retry-After": "7"})

        source, recording, _ = make_source(
            [slow_429, json_response(load_sample("collections.json"))],
            clock=clock,
            max_retries=1,
        )
        source.list_collections()
        assert len(recording.requests) == 2
        # Ответ пришёл спустя 5 секунд, поэтому ждём весь Retry-After=7,
        # а не только оставшиеся 2 секунды от начала запроса.
        assert clock.sleeps == [7.0]

    def test_retry_after_nan_inf_negative_ignored(self) -> None:
        """Мусор в Retry-After (NaN, inf, отрицательное) не берётся в паузу."""
        import math

        for bad_value in ["NaN", "inf", "-5"]:
            clock = FakeClock()
            source, _, _ = make_source(
                [
                    httpx.Response(
                        429, text="too many", headers={"Retry-After": bad_value}
                    ),
                    json_response(load_sample("collections.json")),
                ],
                clock=clock,
            )
            collections = source.list_collections()
            assert len(collections) == 3
            # Пауза перед повтором всё равно была (обычная растущая),
            # но конечная и неотрицательная — мусор из заголовка не попал.
            assert clock.sleeps, f"нет паузы перед повтором при Retry-After={bad_value}"
            assert all(
                math.isfinite(pause) and 0 <= pause <= 60 for pause in clock.sleeps
            ), f"мусор из Retry-After={bad_value} попал в паузу: {clock.sleeps}"

    def test_retry_after_capped_at_reasonable_maximum(self) -> None:
        """Слишком большой Retry-After ограничивается потолком 300 секунд."""
        clock = FakeClock()
        source, _, _ = make_source(
            [
                httpx.Response(
                    429, text="too many", headers={"Retry-After": "100000"}
                ),
                json_response(load_sample("collections.json")),
            ],
            clock=clock,
        )
        source.list_collections()
        assert clock.sleeps
        assert max(clock.sleeps) <= 300.0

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


class TestInterruptionAndClientLifecycle:
    def test_stop_event_interrupts_long_pause(self):
        import json
        import threading
        import time

        from bot.sources.thermos import ThermosSource

        stop = threading.Event()
        client = httpx.Client(
            transport=httpx.MockTransport(
                lambda request: httpx.Response(
                    200,
                    json={"items": [], "count": 0, "page": 1, "pages": 1},
                )
            )
        )
        source = ThermosSource(
            client=client,
            stop_event=stop,
            min_pause_seconds=60,
        )
        try:
            source.search_lots(SearchFilters())
            errors = []

            def second_request():
                try:
                    source.search_lots(SearchFilters())
                except Exception as exc:  # noqa: BLE001 — проверяем тип ниже
                    errors.append(exc)

            worker = threading.Thread(target=second_request)
            worker.start()
            time.sleep(0.1)
            stop.set()
            worker.join(2)
            assert not worker.is_alive()
            assert len(errors) == 1
            assert isinstance(errors[0], SourceNetworkError)
        finally:
            stop.set()
            client.close()

    def test_interrupt_closes_owned_client_during_active_request(self):
        import threading

        from bot.sources.thermos import ThermosSource

        request_started = threading.Event()
        release_request = threading.Event()
        client_closed = threading.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            request_started.set()
            assert release_request.wait(2)
            return httpx.Response(200, json={"items": [], "count": 0})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        original_close = client.close

        def close_client():
            original_close()
            client_closed.set()
            release_request.set()

        client.close = close_client
        source = ThermosSource(client=client)
        source._owns_client = True  # noqa: SLF001 — owned client для interrupt
        errors = []

        def request():
            try:
                source.search_lots(SearchFilters())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=request)
        worker.start()
        assert request_started.wait(2)
        source.interrupt()
        worker.join(2)
        assert not worker.is_alive()
        assert client_closed.is_set()
        assert errors and isinstance(errors[0], SourceNetworkError)
        source.close()  # interrupt уже закрыл client, повторного ожидания нет

    def test_close_waits_for_active_http_request(self):
        import threading
        import time

        from bot.sources.thermos import ThermosSource

        request_started = threading.Event()
        release_request = threading.Event()
        client_closed = threading.Event()

        def handler(request: httpx.Request) -> httpx.Response:
            request_started.set()
            assert release_request.wait(2)
            return httpx.Response(200, json={"items": [], "count": 0})

        client = httpx.Client(transport=httpx.MockTransport(handler))
        original_close = client.close

        def close_client():
            original_close()
            client_closed.set()

        client.close = close_client
        source = ThermosSource(client=client)
        source._owns_client = True  # noqa: SLF001 — проверяем ownership close()
        errors = []

        def request():
            try:
                source.search_lots(SearchFilters())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        worker = threading.Thread(target=request)
        worker.start()
        assert request_started.wait(2)
        closer = threading.Thread(target=source.close)
        closer.start()
        time.sleep(0.1)
        assert not client_closed.is_set()
        release_request.set()
        worker.join(2)
        closer.join(2)
        assert not worker.is_alive()
        assert not closer.is_alive()
        assert client_closed.is_set()
        assert errors and isinstance(errors[0], SourceNetworkError)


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
