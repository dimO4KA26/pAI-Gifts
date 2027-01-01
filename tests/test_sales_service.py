from datetime import datetime, timezone
from concurrent.futures import ThreadPoolExecutor
import threading

import pytest

from bot.sources.exceptions import SourceError, SourceNotReady
from bot.sources.models import CompletedSale, SalesPage
from bot.storage.database import FilterStorage, SalesCheckpoint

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


def collector(feed, storage, now=NOW, max_pages=1):
    from bot.services.sales_service import SalesCollector

    return SalesCollector(feed, storage, max_pages=max_pages,
                          now_provider=lambda: datetime.fromtimestamp(now, timezone.utc))


def test_one_page_each_cycle_and_reopen_keeps_filters_and_cursor(tmp_path):
    path = tmp_path / "data.db"
    feed = Feed([SalesPage((), "cursor-1", 100)])
    with FilterStorage(path) as storage:
        collector(feed, storage).sync_once()
    assert len(feed.calls) == 1
    assert feed.calls[0] == dict(start_utime=NOW-300-86400, end_utime=NOW-300,
                                 cursor=None, limit=100, wait_until_ready=False)
    feed2 = Feed([SalesPage((), "cursor-2", 100)])
    with FilterStorage(path) as storage:
        collector(feed2, storage, now=NOW+86400).sync_once()
    assert feed2.calls[0] == {**feed.calls[0], "cursor": "cursor-1"}


def test_empty_accepted_page_follows_raw_cursor_then_restarts_from_latest_with_overlap():
    feed = Feed([SalesPage((), "next", 100), SalesPage((), None, 0), SalesPage((), None, 0)])
    with FilterStorage(":memory:") as storage:
        sync = collector(feed, storage)
        sync.sync_once()
        sync.sync_once()
        sync.sync_once()
    assert feed.calls[1] == {**feed.calls[0], "cursor": "next"}
    assert feed.calls[2]["start_utime"] == NOW-900
    assert feed.calls[2]["cursor"] is None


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
                                None, False, 0, watermark=NOW-300), now=NOW)
        sync = collector(feed, storage)
        for _ in range(3):
            sync.sync_once()
        assert len(storage.list_sales(ADDRESS, now=NOW)) == 1
    assert feed.calls[2]["start_utime"] == NOW-900


def test_max_pages_preserves_watermark_and_tail_cursor_across_reopen(tmp_path):
    path = tmp_path / "sales.db"
    before = SalesCheckpoint("toncenter", NOW-2000, NOW-300, None, False, 0,
                             watermark=NOW-1400)
    sales = [CompletedSale("toncenter", "trace", str(i), ADDRESS, 1000000000, when)
             for i, when in enumerate((NOW-400, NOW-800, NOW-1800))]
    feed = Feed([SalesPage((sales[0],), "c1", 100, NOW-400, NOW-400),
                 SalesPage((sales[1],), "c2", 100, NOW-800, NOW-800)])
    with FilterStorage(path) as storage:
        storage.save_sales_page((), before, now=NOW)
        assert collector(feed, storage, max_pages=2).sync_once() == 2
        partial = storage.get_sales_checkpoint("toncenter")
        assert partial.cursor == "c2" and not partial.complete
        assert partial.watermark == NOW-1400
        assert len(storage.list_sales(ADDRESS, now=NOW)) == 2
    resumed = Feed([SalesPage((sales[2],), "c3", 100, NOW-1800, NOW-1800),
                    SalesPage((), "unused", 100, NOW-2100, NOW-2100)])
    with FilterStorage(path) as storage:
        assert collector(resumed, storage, now=NOW+10000, max_pages=2).sync_once() == 1
        done = storage.get_sales_checkpoint("toncenter")
        assert done.complete and done.cursor is None
        assert done.watermark == NOW-300  # frozen upper bound, not restart's now
        assert len(storage.list_sales(ADDRESS, now=NOW+10000)) == 3
    assert len(feed.calls) == 2 and len(resumed.calls) == 2
    assert resumed.calls[0] == {**feed.calls[0], "cursor": "c2"}


def test_mixed_raw_page_does_not_stop_at_first_old_or_filtered_action():
    sale = CompletedSale("toncenter", "t", "a", ADDRESS, 1000000000, NOW-1000)
    feed = Feed([SalesPage((sale,), "next", 3, NOW-2100, NOW-100),
                 SalesPage((), "older", 2, NOW-2200, NOW-2100)])
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((), SalesCheckpoint("toncenter", NOW-2000, NOW-300,
                                None, False, 0, watermark=NOW-1400), now=NOW)
        assert collector(feed, storage, max_pages=2).sync_once() == 1
        assert len(feed.calls) == 2
        assert storage.get_sales_checkpoint("toncenter").watermark == NOW-300
        assert storage.get_sales_checkpoint("toncenter").complete


def test_equal_lower_boundary_continues_for_distinct_same_second_purchases():
    sales = [CompletedSale("toncenter", "t", str(i), ADDRESS, 1000000000, NOW-2000)
             for i in range(2)]
    feed = Feed([SalesPage((s,), f"next{i}", 1, NOW-2000, NOW-2000)
                 for i, s in enumerate(sales)] + [SalesPage((), None, 0)])
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((), SalesCheckpoint("toncenter", NOW-2000, NOW-300,
                                None, False, 0, watermark=NOW-1400), now=NOW)
        assert collector(feed, storage, max_pages=3).sync_once() == 2
        assert len(storage.list_sales(ADDRESS, now=NOW)) == 2
        assert storage.get_sales_checkpoint("toncenter").complete


@pytest.mark.parametrize("error", [SourceError("offline"), SourceNotReady("cooldown")])
def test_later_page_failure_keeps_last_committed_page_and_watermark(error):
    sale = CompletedSale("toncenter", "t", "a", ADDRESS, 1000000000, NOW-600)
    feed = Feed([SalesPage((sale,), "safe", 100, NOW-600, NOW-600), error])
    with FilterStorage(":memory:") as storage:
        assert collector(feed, storage, max_pages=2).sync_once() == 1
        state = storage.get_sales_checkpoint("toncenter")
        assert state.cursor == "safe" and not state.complete
        assert state.watermark == 0
        assert state.last_error == (None if isinstance(error, SourceNotReady) else "SourceError")
        assert storage.list_sales(ADDRESS, now=NOW) == (sale,)


def test_legacy_ascending_progress_replays_from_head_without_losing_lower_bound():
    feed = Feed([SalesPage((), "descending", 100, NOW-500, NOW-400)])
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((), SalesCheckpoint("toncenter", NOW-86400, NOW-80000,
                                "ascending", False, NOW-20000), now=NOW)
        collector(feed, storage).sync_once()
        state = storage.get_sales_checkpoint("toncenter")
        assert feed.calls[0]["cursor"] is None
        assert feed.calls[0]["start_utime"] == NOW-86400
        assert state.watermark == 0 and not state.complete
        assert state.cursor == "descending"


def test_clock_rollback_does_not_regress_completed_watermark():
    feed = Feed([SalesPage((), None, 0)])
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((), SalesCheckpoint("toncenter", NOW-1000, NOW-300,
                                None, True, NOW, watermark=NOW-300), now=NOW)
        collector(feed, storage, now=NOW-100).sync_once()
        assert storage.get_sales_checkpoint("toncenter").watermark == NOW-300


def test_large_clock_rollback_failed_fetch_reopen_and_recovery_preserve_collected_sales(tmp_path):
    path = tmp_path / "rollback.db"
    sale = CompletedSale("toncenter", "t", "collected", ADDRESS, 1000000000, NOW-1800)
    with FilterStorage(path) as storage:
        storage.save_sales_page((sale,), SalesCheckpoint("toncenter", NOW-3600, NOW-300,
                                None, True, NOW, watermark=NOW-300), now=NOW)
        assert storage.list_sales(ADDRESS, now=NOW) == (sale,)
        collector(Feed([SourceError("offline")]), storage, now=NOW-3600).sync_once()
        state = storage.get_sales_checkpoint("toncenter")
        assert state.watermark == NOW-300 and not state.complete
        assert state.last_error == "SourceError"
        # Hide relative-future data now, but do not physically erase observations.
        assert storage.list_sales(ADDRESS, now=NOW-3600) == ()
    with FilterStorage(path) as storage:
        # This sale is outside the resumed lower bound and will not be fetched again.
        assert storage.get_sales_checkpoint("toncenter").window_start == NOW-900
        assert storage.list_sales(ADDRESS, now=NOW+60) == (sale,)
        collector(Feed([SalesPage((), None, 0)]), storage, now=NOW+60).sync_once()
        assert storage.list_sales(ADDRESS, now=NOW+60) == (sale,)
        assert storage.get_sales_checkpoint("toncenter").watermark == NOW-300


@pytest.mark.parametrize("budget", [0, -1, 11, True, 1.5])
def test_invalid_page_budget_is_rejected(budget):
    with FilterStorage(":memory:") as storage:
        with pytest.raises(ValueError):
            collector(Feed([]), storage, max_pages=budget)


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
