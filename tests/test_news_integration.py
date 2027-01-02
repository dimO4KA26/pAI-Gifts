import pytest

from bot.services.access import AccessPolicy
from bot.services.gift_service import GiftService
from bot.services.message_router import MessageRouter
from bot.services.notification_service import NotificationService, NotificationSettings
from tests.fakes import FakeGiftSource
from tests.test_news_service import Clock, prepare
from tests.test_news_storage import NOW, page, post
from tests.test_notifications import pair, source_for
from bot.storage.database import FilterStorage


def test_news_runs_after_lot_and_history_and_not_in_lot_budget():
    events = []
    delivery = [0.0]

    class Sender:
        def send(self, text, buttons):
            events.append("news" if text.startswith("Новости") else "lot")
            return True

    class History:
        def set_stop_event(self, event):
            pass

        def sync_once(self):
            events.append("history")

        def status_text(self):
            return "History status"

    def wait(seconds):
        assert seconds == 1
        delivery[0] += seconds
        return False

    with FilterStorage(":memory:") as db:
        news = prepare(db)
        cheap, expensive = pair()
        listing = source_for([cheap, expensive])
        saved = db.add_filter("Xmas Stocking", model="Snow")
        db.initialize_filter(saved.id, [])
        worker = NotificationService(listing, db, Sender(), owner_id=42,
                                     settings=NotificationSettings(60, 1), now_provider=Clock(),
                                     news_service=news, sales_collector=History(),
                                     delivery_clock=lambda: delivery[0], delivery_wait=wait)
        assert worker.run_cycle() == 1
        assert events == ["lot", "history", "news"]
        assert db.count_sent_since(NOW-3600) == 1
        assert worker.status_snapshot().last_error is None
        assert "Радар новостей" in worker.status()
        assert delivery[0] == 1
        worker.run_cycle()
        assert events == ["lot", "history", "news", "history"]


@pytest.mark.parametrize("cancel", ["pause", "stop"])
def test_pause_stop_during_spacing_cancels_news_without_attempt(cancel):
    with FilterStorage(":memory:") as db:
        news = prepare(db)
        sent = []

        class Sender:
            def send(self, *args):
                sent.append(args)
                return True

        worker = NotificationService(FakeGiftSource(), db, Sender(), news_service=news,
                                     now_provider=Clock(), delivery_clock=lambda: 0)
        worker._last_delivery_attempt = 0

        def wait(seconds):
            getattr(worker, cancel)()
            return False

        worker._delivery_wait = wait
        assert worker.run_cycle() == 0
        assert not sent
        assert db.news.delivery_state()["last_attempt"] is None
        worker.run_cycle()
        assert len(news._source.calls) == 1


def test_unexpected_news_exception_is_not_a_thermos_failure_and_no_sender_no_send():
    with FilterStorage(":memory:") as db:
        news = prepare(db)

        def broken():
            raise RuntimeError("news failed")

        news.sync_once = broken
        worker = NotificationService(FakeGiftSource(), db, None, news_service=news, now_provider=Clock())
        assert worker.run_cycle() == 0
        assert worker.status_snapshot().last_error is None
        assert worker._consecutive_failures == 0
        assert "RuntimeError" in worker.status()
        assert db.news.delivery_state()["last_attempt"] is None


@pytest.mark.parametrize("elapsed,attempt", [(901, True), (-1, False), (3600, True)])
def test_pending_allows_collection_when_retry_cannot_run(elapsed, attempt):
    class Sender:
        def send(self, *args):
            pytest.fail("unexpected retry")

    with FilterStorage(":memory:") as db:
        clock = Clock()
        news = prepare(db, clock=clock)
        assert news.deliver(lambda *args: False, ready=lambda: attempt) == attempt
        saved = db.news.pending()
        assert saved is not None
        clock.value += elapsed
        sender = None if elapsed == 3600 else Sender()
        worker = NotificationService(FakeGiftSource(), db, sender, news_service=news, now_provider=clock)
        assert worker.run_cycle() == 0
        assert news._source.calls == ["telegram"]
        assert db.news.states()[0]["last_success"] == clock.value
        assert db.news.pending() == saved
        assert db.news.delivery_state()["last_attempt"] == (NOW if attempt else None)


def test_pending_retry_never_http_and_news_to_lot_spacing():
    delivery = [0.0]
    with FilterStorage(":memory:") as db:
        clock = Clock()
        news = prepare(db, clock=clock)
        news.deliver(lambda *args: False)
        clock.value += 3600
        calls = []

        class Sender:
            def send(self, text, buttons):
                calls.append(text)
                return True

        def wait(seconds):
            delivery[0] += seconds
            return False

        listing = FakeGiftSource()
        worker = NotificationService(listing, db, Sender(), news_service=news, now_provider=clock,
                                     delivery_clock=lambda: delivery[0], delivery_wait=wait)
        assert worker.run_cycle() == 0
        assert news._source.calls == []
        cheap, expensive = pair()
        source = source_for([cheap, expensive])
        worker._source = source
        worker._filters._source = source
        saved = db.add_filter("Xmas Stocking", model="Snow")
        db.initialize_filter(saved.id, [])
        assert worker.run_cycle() == 1
        assert len(calls) == 2
        assert delivery[0] == 1


def test_owner_news_and_status_read_locally_even_without_worker():
    with FilterStorage(":memory:") as db:
        page(db.news, [post(1)])
        news = prepare(db)
        router = MessageRouter(AccessPolicy("42"), GiftService(FakeGiftSource()), news_service=news)
        before = db._connection.total_changes
        assert router.handle_message_reply("/news@MyBot", 42).buttons
        assert "Радар новостей" in router.handle_message("/status", 42)
        assert "/news" in router.handle_message("/help", 42)
        assert "Радар новостей" not in router.handle_message("/news", 43)
        setup = MessageRouter(AccessPolicy(None), GiftService(FakeGiftSource()), news_service=news)
        assert "Радар новостей" not in setup.handle_message("/news", 42)
        assert news._source.calls == []
        assert db._connection.total_changes == before


def test_warning_and_news_share_spacing_both_directions():
    value = [0.0]
    sends = []

    class Sender:
        def send(self, text, buttons):
            sends.append((value[0], text))
            return True

    def wait(seconds):
        value[0] += seconds
        return False

    with FilterStorage(":memory:") as db:
        news = prepare(db)
        worker = NotificationService(FakeGiftSource(), db, Sender(), news_service=news,
                                     now_provider=Clock(), delivery_clock=lambda: value[0], delivery_wait=wait)
        worker._consecutive_failures = 3
        worker._warn_on_long_failure()
        news.deliver(worker._send_news, ready=worker._delivery_ready)
        worker._failure_warning_sent = False
        worker._warn_on_long_failure()
        assert [when for when, _ in sends] == [0, 1, 2]
        assert "Thermos" in sends[0][1]
        assert sends[1][1].startswith("Новости")


def test_paused_disabled_and_no_sender_do_not_fetch_or_claim_delivery():
    with FilterStorage(":memory:") as db:
        news = prepare(db)
        worker = NotificationService(FakeGiftSource(), db, None, news_service=news, now_provider=Clock())
        worker.pause()
        worker.run_cycle()
        assert not news._source.calls
        worker.resume()
        worker.run_cycle()
        assert len(news._source.calls) == 1
        assert db.news.delivery_state()["last_attempt"] is None
        assert db.news.pending() is None
        worker.stop()
        worker.stop()
        worker.run_cycle()
        assert len(news._source.calls) == 1
