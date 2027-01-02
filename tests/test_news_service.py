import threading
from datetime import datetime, timezone

import pytest

from bot.services.news_service import NewsService
from bot.sources.news import NewsPost, NewsSourceError
from bot.storage.database import FilterStorage
from tests.test_news_storage import NOW, page, post


class Clock:
    def __init__(self):
        self.value = NOW

    def __call__(self):
        return datetime.fromtimestamp(self.value, timezone.utc)


class Source:
    def __init__(self, db, *, fail=False):
        self.db = db
        self.fail = fail
        self.calls = []
        self.stopped = False

    def set_stop_event(self, event):
        self.event = event

    def interrupt(self):
        self.stopped = True

    def fetch(self, source):
        self.calls.append(source)
        state = next(r for r in self.db.news.states() if r["source"] == source)
        assert state["last_attempt"] is not None
        if self.fail:
            raise NewsSourceError("HTTP429", retry_after=7200)
        return (NewsPost(source, 1, NOW, "New gifts"),)


def prepare(db, *, clock=None):
    page(db.news, [post(1)])
    page(db.news, [post(i) for i in range(2, 9)])
    clock = clock or Clock()
    return NewsService(db, Source(db), now_provider=clock)


def test_one_source_per_tick_with_persistent_error_scheduling():
    with FilterStorage(":memory:") as db:
        source = Source(db, fail=True)
        service = NewsService(db, source, now_provider=Clock())
        service.sync_once()
        assert source.calls == ["telegram"]
        assert db.news.states()[0]["next_attempt"] == NOW+7200
        service.sync_once()
        assert source.calls == ["telegram", "portals_community"]
        assert "NewsSourceError" in service.status_text()
        assert not db.news.states()[0]["initialized"]


def test_success_baselines_and_local_reads_never_mutate_or_fetch():
    with FilterStorage(":memory:") as db:
        source = Source(db)
        service = NewsService(db, source, now_provider=Clock())
        service.sync_once()
        before = db._connection.total_changes
        assert len(service.reply().buttons) == 1
        assert "пауза" in service.reply(paused=True).text
        disabled = NewsService(db, now_provider=Clock())
        assert len(disabled.reply().buttons) == 1
        assert "выключен" in disabled.status_text()
        disabled.sync_once()
        disabled.deliver(lambda *args: pytest.fail("disabled sender"))
        assert db._connection.total_changes == before
        assert source.calls == ["telegram"]
        assert db.news.candidates(now=NOW) == ()


@pytest.mark.parametrize("failure", [False, "exception"])
def test_saved_digest_failure_hour_gate_restart_original_and_remaining_posts(tmp_path, failure):
    path = tmp_path / "bot.db"
    clock = Clock()
    with FilterStorage(path) as db:
        service = prepare(db, clock=clock)
        calls = []

        def send(text, buttons):
            assert db.news.pending()["text"] == text
            assert db.news.delivery_state()["last_attempt"] == NOW
            calls.append(text)
            if failure == "exception":
                raise RuntimeError("failed")
            return False

        assert service.deliver(send)
        old = db.news.pending()
        assert len(old["items"]) == 5
        clock.value += 3599
        assert not service.deliver(send)
    with FilterStorage(path) as db:
        source = Source(db)
        service = NewsService(db, source, now_provider=clock)
        page(db.news, [post(2, text="EDIT"), post(9)])
        clock.value += 1

        def success(text, buttons):
            assert text == old["text"]
            assert len(buttons) == 5
            return True

        assert service.deliver(success)
        assert not source.calls  # delivery never HTTP, including reopen.
        assert db.news.pending() is None
        assert [r["post_id"] for r in db.news.candidates(now=clock.value)] == [7, 8, 9]


def test_no_sender_or_ready_cancel_stop_does_not_consume_attempt():
    with FilterStorage(":memory:") as db:
        service = prepare(db)
        assert not service.deliver(None)
        assert db.news.pending() is None
        assert not service.deliver(lambda *a: pytest.fail("cancelled"), ready=lambda: False)
        assert db.news.pending() is not None
        assert db.news.delivery_state()["last_attempt"] is None
        service.set_stop_event(threading.Event())
        service.stop()
        service.sync_once()
        assert service._source.stopped
        assert not service._source.calls
        assert not service.deliver(lambda *a: pytest.fail("stopped"))
        assert db.news.delivery_state()["last_attempt"] is None


def test_age_after_ready_and_clock_rollback_never_send_future_or_delete_it():
    with FilterStorage(":memory:") as db:
        clock = Clock()
        service = prepare(db, clock=clock)
        assert not service.deliver(lambda *a: True, ready=lambda: False)
        saved = db.news.pending()
        clock.value -= 1
        assert not service.deliver(lambda *a: pytest.fail("future snapshot"))
        assert db.news.pending() == saved

        def too_late():
            clock.value = NOW+86401
            return True

        assert not service.deliver(lambda *a: pytest.fail("expired snapshot"), ready=too_late)
        assert db.news.pending() is None
        assert db.news.delivery_state()["skipped_age"] == 7
        assert db.news.delivery_state()["last_attempt"] is None


def test_promo_does_not_consume_digest_slot_or_appear_in_local_news():
    with FilterStorage(":memory:") as db:
        page(db.news, [post(1)])
        source = Source(db)
        source.fetch = lambda name: (
            post(2, text="Stake gifts for 200% APR profit! Instant withdrawals."),
            post(3, text="Portals marketplace fee changed to 1%. Join our giveaway!"),
        )
        service = NewsService(db, source, now_provider=Clock())
        service.sync_once()
        sent = []
        assert service.deliver(lambda text, buttons: sent.append((text, buttons)) is None)
        text, buttons = sent[0]
        assert [b.url for b in buttons] == ["https://t.me/telegram/3"]
        assert "APR" not in text and "APR" not in service.reply().text
        assert db.news.candidates(now=NOW) == ()


def test_empty_status_distinguishes_never_loaded_error_and_filtered():
    with FilterStorage(":memory:") as db:
        service = NewsService(db, Source(db), now_provider=Clock())
        assert "не загружено" in service.reply().text
        db.news.fail_source("telegram", "HTTP503", now=NOW)
        assert "HTTP503" in service.reply().text
        db.news.save_page("telegram", [post(1)], (None,), now=NOW)
        assert "не подошло" in service.reply().text
