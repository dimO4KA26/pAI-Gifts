from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from bot.sources.exceptions import SourceError
from bot.sources.models import CompletedSale, SalesPage
from bot.storage.database import FilterStorage

NOW = 1700000000
ADDRESS = "0:" + "ab"*32


class Feed:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.calls = []

    def fetch_sales(self, **kwargs):
        self.calls.append(kwargs)
        result = next(self.pages)
        if isinstance(result, Exception):
            raise result
        return result

    def set_stop_event(self, event):
        self.stop_event = event

    def interrupt(self):
        self.stop_event.set()


def collector(feed, storage, now=NOW):
    from bot.services.sales_service import SalesCollector

    return SalesCollector(feed, storage,
                          now_provider=lambda: datetime.fromtimestamp(now, timezone.utc))


def test_one_page_each_cycle_and_reopen_keeps_filters_and_cursor(tmp_path):
    path = tmp_path / "data.db"
    feed = Feed([SalesPage((), "cursor-1", 100)])
    with FilterStorage(path) as storage:
        collector(feed, storage).sync_once()
    assert len(feed.calls) == 1
    assert feed.calls[0] == dict(start_utime=NOW-300-86400, end_utime=NOW-300-86400+3600,
                                 cursor=None, limit=100, wait_until_ready=False)
    feed2 = Feed([SalesPage((), "cursor-2", 100)])
    with FilterStorage(path) as storage:
        collector(feed2, storage, now=NOW+86400).sync_once()
    assert feed2.calls[0] == {**feed.calls[0], "cursor": "cursor-1"}


def test_empty_accepted_page_follows_raw_cursor_then_window_boundary():
    feed = Feed([SalesPage((), "next", 100), SalesPage((), None, 0), SalesPage((), None, 0)])
    with FilterStorage(":memory:") as storage:
        sync = collector(feed, storage)
        sync.sync_once()
        sync.sync_once()
        sync.sync_once()
    assert feed.calls[1] == {**feed.calls[0], "cursor": "next"}
    assert feed.calls[2]["start_utime"] == feed.calls[0]["end_utime"]


def test_failure_retries_same_initial_window_without_losing_history():
    feed = Feed([SourceError("offline"), SalesPage((), None, 0)])
    with FilterStorage(":memory:") as storage:
        collector(feed, storage).sync_once()
        assert "SourceError" in collector(feed, storage).status_text()
        collector(feed, storage, now=NOW+10000).sync_once()
    assert feed.calls[1] == feed.calls[0]


def test_page_and_checkpoint_replay_deduplicates_boundary_events():
    from bot.storage.database import SalesCheckpoint

    sale = CompletedSale("toncenter", "t", "a", ADDRESS, 1000000000, NOW-600)
    feed = Feed([SalesPage((sale,), "next", 1), SalesPage((sale,), None, 1),
                 SalesPage((sale,), None, 1)])
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((), SalesCheckpoint("toncenter", NOW-900, NOW-300,
                                None, False, 0), now=NOW)
        sync = collector(feed, storage)
        for _ in range(3):
            sync.sync_once()
        assert len(storage.list_sales(ADDRESS, now=NOW)) == 1
    assert feed.calls[2]["start_utime"] == NOW-900


def test_non_progressing_cursor_is_failure_not_silent_window_completion():
    feed = Feed([SalesPage((), "same", 1), SalesPage((), "same", 1)])
    with FilterStorage(":memory:") as storage:
        sync = collector(feed, storage)
        sync.sync_once()
        sync.sync_once()
        assert storage.get_sales_checkpoint("toncenter").cursor == "same"
        assert "ошибка" in sync.status_text().lower()


def test_overlapping_sync_and_stop_never_start_another_page():
    entered = threading.Event()
    release = threading.Event()

    class SlowFeed(Feed):
        def fetch_sales(self, **kwargs):
            entered.set()
            assert release.wait(2)
            return super().fetch_sales(**kwargs)

    feed = SlowFeed([SalesPage((), None, 0)])
    with FilterStorage(":memory:") as storage:
        sync = collector(feed, storage)
        with ThreadPoolExecutor(max_workers=1) as pool:
            pending = pool.submit(sync.sync_once)
            assert entered.wait(2)
            assert sync.sync_once() == 0
            release.set()
            pending.result(timeout=2)
        sync.stop()
        assert sync.sync_once() == 0
    assert len(feed.calls) == 1


def test_local_history_with_collection_disabled_and_no_history_are_honest():
    from bot.services.sales_service import SalesService

    with FilterStorage(":memory:") as storage:
        service = SalesService(storage, now_provider=lambda: datetime.fromtimestamp(NOW, timezone.utc))
        missing = service.history(ADDRESS)
        assert "нет данных" in missing.lower()
        assert "выключен" in missing
        assert "10000" in missing and "24" in missing
        assert "/sales" in service.history("not-an-address")
        sale = CompletedSale("toncenter", "t", "a", ADDRESS, 1000000000, NOW-90000)
        from bot.storage.database import SalesCheckpoint
        storage.save_sales_page((sale,), SalesCheckpoint("toncenter", NOW-100000,
                                NOW-300, None, True, NOW), now=NOW)
        text = service.history(ADDRESS)
        assert "Покупок в выборке: 1" in text
        assert "TON Center" in text
        assert "UTC" in text
        assert "1 TON" in text
        assert "чистый результат неизвестен" in text
        assert "неизвестен" in text
