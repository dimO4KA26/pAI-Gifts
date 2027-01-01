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
