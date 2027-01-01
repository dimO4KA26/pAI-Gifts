from datetime import datetime, timezone

import httpx
import pytest

from bot.services.access import AccessPolicy
from bot.services.gift_service import GiftService
from bot.services.message_router import MessageRouter
from bot.services.notification_service import NotificationService
from bot.services.sales_service import SalesCollector, SalesService
from bot.sources.models import BuyOrderResult, SearchResult
from bot.sources.toncenter import ToncenterSource
from bot.storage.database import FilterStorage
from tests.fakes import FakeGiftSource, make_lot

NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)
ADDRESS = "0:" + "ab"*32


def test_owner_sales_command_is_local_and_existing_access_policy_applies():
    def forbidden(request):
        pytest.fail("a history command must not perform HTTP")

    source = ToncenterSource(client=httpx.Client(transport=httpx.MockTransport(forbidden)))
    with FilterStorage(":memory:") as storage:
        collector = SalesCollector(source, storage)
        history = SalesService(storage, collector)
        router = MessageRouter(AccessPolicy("42"), GiftService(FakeGiftSource()), sales_service=history)
        assert "Нет данных" in router.handle_message("/sales " + ADDRESS, 42)
        assert "TON Center" not in router.handle_message("/sales " + ADDRESS, 43)
        assert "/sales" in router.handle_message("/help", 42)
        setup = MessageRouter(AccessPolicy(None), GiftService(FakeGiftSource()), sales_service=history)
        assert "Нет данных" not in setup.handle_message("/sales " + ADDRESS, 42)


def test_history_failure_is_after_real_alert_and_does_not_change_delivery_budget():
    events = []

    def handle(request):
        events.append("history GET")
        return httpx.Response(500)

    class Sender:
        def send(self, text, buttons=()):
            events.append("alert delivered")
            return True

    cheap = make_lot(price_nano=7_000_000_000)
    expensive = make_lot(external_id="expensive", price_nano=10_000_000_000)
    listing = FakeGiftSource(search_result=SearchResult([cheap, expensive], 2),
                             buy_order_result=BuyOrderResult([]),
                             lots={(cheap.marketplace, cheap.external_id): cheap})
    with FilterStorage(":memory:") as storage:
        saved = storage.add_filter("Xmas Stocking", model="Snow")
        storage.initialize_filter(saved.id, [])
        source = ToncenterSource(client=httpx.Client(transport=httpx.MockTransport(handle)))
        collector = SalesCollector(source, storage, now_provider=lambda: NOW)
        notifications = NotificationService(listing, storage, Sender(), owner_id=42,
                                             now_provider=lambda: NOW, sales_collector=collector)
        assert notifications.run_cycle() == 1
        assert events == ["alert delivered", "history GET"]
        assert storage.count_sent_since(int(NOW.timestamp())-3600) == 1
        assert notifications.status_snapshot().last_error is None
        assert "SourceHTTPError" in notifications.status()
        notifications.pause()
        notifications.run_cycle()
        assert events == ["alert delivered", "history GET"]
        notifications.resume()
        notifications.stop()
        assert notifications.run_cycle() == 0
        assert events == ["alert delivered", "history GET"]


def test_absent_history_service_returns_clear_unavailable_message():
    router = MessageRouter(AccessPolicy("42"), GiftService(FakeGiftSource()))
    assert "не настроена" in router.handle_message("/sales " + ADDRESS, 42)


@pytest.mark.parametrize("success", [None, "true", 1, {}, "missing"])
def test_mixed_malformed_success_page_keeps_sales_and_continuation_uncommitted(success):
    from bot.storage.database import SalesCheckpoint
    from tests.test_toncenter import purchase

    timestamp = int(NOW.timestamp())
    good = purchase(action_id="valid", trace_end_utime=timestamp-600)
    bad = purchase(action_id="malformed", trace_end_utime=timestamp-600, success=success)
    if success == "missing":
        del bad["success"]
    response = {"actions": [good, bad], "next_cursor": "must-not-commit"}
    source = ToncenterSource(client=httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=response))))
    with FilterStorage(":memory:") as storage:
        before = SalesCheckpoint("toncenter", timestamp-900, timestamp-300,
                                 "original", False, timestamp-100, watermark=timestamp-900)
        storage.save_sales_page((), before, now=timestamp)
        collector = SalesCollector(source, storage, now_provider=lambda: NOW)
        collector.sync_once()
        after = storage.get_sales_checkpoint("toncenter")
        assert after.cursor == "original"
        assert after.updated_at == before.updated_at
        assert not after.complete
        assert after.last_error == "SourceParseError"
        assert storage.list_sales(ADDRESS, now=timestamp) == ()


@pytest.mark.parametrize("status", [429, 503])
def test_long_history_cooldown_defers_without_starving_later_alert_cycles(status):
    from tests.test_toncenter import Clock

    clock = Clock()
    starts = []
    waits = []

    def handle(request):
        starts.append(clock())
        if len(starts) == 1:
            return httpx.Response(status, headers={"Retry-After": "3600"})
        return httpx.Response(200, json={"actions": []})

    def must_not_wait(seconds):
        waits.append(seconds)
        raise AssertionError("optional history must defer, not wait inside the alert worker")

    delivered = []

    class Sender:
        def send(self, text, buttons=()):
            delivered.append(text)
            return True

    listing = FakeGiftSource(buy_order_result=BuyOrderResult([]))
    with FilterStorage(":memory:") as storage:
        saved = storage.add_filter("Xmas Stocking", model="Snow")
        storage.initialize_filter(saved.id, [])
        source = ToncenterSource(client=httpx.Client(transport=httpx.MockTransport(handle)),
                                 clock=clock, wait=must_not_wait)
        collector = SalesCollector(source, storage, now_provider=lambda: NOW)
        notifications = NotificationService(listing, storage, Sender(), owner_id=42,
                                             now_provider=lambda: NOW, sales_collector=collector)
        assert notifications.run_cycle() == 0
        before = storage.get_sales_checkpoint("toncenter")
        assert before.last_error == "SourceHTTPError"
        cheap = make_lot(price_nano=7_000_000_000)
        expensive = make_lot(external_id="expensive", price_nano=10_000_000_000)
        listing.search_result = SearchResult([cheap, expensive], 2)
        listing.lots[(cheap.marketplace, cheap.external_id)] = cheap
        clock.value = 1060.0
        assert notifications.run_cycle() == 1
        assert len(delivered) == 1
        assert waits == []
        assert starts == [1000.0]
        assert storage.get_sales_checkpoint("toncenter") == before
        clock.value = 4600.0
        assert notifications.run_cycle() == 0
        assert starts == [1000.0, 4600.0]
        assert storage.get_sales_checkpoint("toncenter").complete


def test_descending_source_storage_replays_new_head_after_finishing_frozen_range():
    from bot.storage.database import SalesCheckpoint
    from tests.test_toncenter import Clock, purchase

    timestamp = int(NOW.timestamp())
    clock = Clock()
    requests = []
    pages = iter([
        {"actions": [purchase(action_id=name, trace_end_utime=timestamp-offset)
                     for name, offset in (("new", 100), ("inside", 600), ("old", 1100))],
         "next_cursor": "tail"},
        {"actions": [purchase(action_id="old", trace_end_utime=timestamp-1100)],
         "next_cursor": "stop-here"},
        {"actions": [purchase(action_id="new", trace_end_utime=timestamp-100)],
         "next_cursor": None},
    ])

    def handle(request):
        requests.append(dict(request.url.params))
        clock.value += 1  # each response arrives after the normal HTTP gate
        return httpx.Response(200, json=next(pages))

    source = ToncenterSource(client=httpx.Client(transport=httpx.MockTransport(handle)),
                             clock=clock)
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((), SalesCheckpoint("toncenter", timestamp-900,
                                timestamp-300, None, False, 0,
                                watermark=timestamp-300), now=timestamp)
        sync = SalesCollector(source, storage, now_provider=lambda: NOW, max_pages=2)
        assert sync.sync_once() == 1
        state = storage.get_sales_checkpoint("toncenter")
        assert state.complete and state.watermark == timestamp-300
        assert [s.action_id for s in storage.list_sales(ADDRESS, now=timestamp)] == ["inside"]
        later = datetime.fromtimestamp(timestamp+600, timezone.utc)
        assert SalesCollector(source, storage, now_provider=lambda: later).sync_once() == 1
        assert {s.action_id for s in storage.list_sales(ADDRESS, now=timestamp+600)} == {"inside", "new"}
        assert storage.get_sales_checkpoint("toncenter").watermark == timestamp+300
    assert requests[0] == {"action_type": "nft_purchase", "limit": "100", "sort": "desc"}
    assert requests[1] == {**requests[0], "cursor": "tail"}
    assert requests[2] == requests[0]
