from dataclasses import replace
import sqlite3

import pytest

from bot.sources.models import CompletedSale
from bot.storage.database import FilterStorage

ADDRESS = "0:" + "ab" * 32
NOW = 1700000000


def sale(action="a", **kwargs):
    fields = dict(source="toncenter", trace_id="trace", action_id=action,
                  nft_address=ADDRESS, price_nano=1000000000, occurred_at=NOW)
    fields.update(kwargs)
    return CompletedSale(**fields)


def checkpoint(**kwargs):
    from bot.storage.database import SalesCheckpoint

    fields = dict(source="toncenter", window_start=NOW-3600, window_end=NOW,
                  cursor="next", complete=False, updated_at=NOW, watermark=NOW-3600)
    fields.update(kwargs)
    return SalesCheckpoint(**fields)


def test_sales_and_cursor_survive_reopen_and_composite_dedup(tmp_path):
    path = tmp_path / "old.db"
    with FilterStorage(path) as storage:
        original_filter = storage.add_filter("Toy Bear")
        storage.save_sales_page((sale(), sale("b"), sale(trace_id="other")),
                                checkpoint(), now=NOW)
        storage.save_sales_page((sale(),), checkpoint(cursor="later"), now=NOW)
    with FilterStorage(path) as storage:
        assert storage.get_sales_checkpoint("toncenter").cursor == "later"
        assert storage.get_sales_checkpoint("toncenter").watermark == NOW-3600
        assert len(storage.list_sales(ADDRESS, now=NOW)) == 3
        assert storage.list_filters()[0].id == original_filter.id
        assert storage.list_sales("0:" + "cd" * 32, now=NOW) == ()


def test_page_inserts_roll_back_if_checkpoint_write_fails():
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((sale(),), checkpoint(), now=NOW)
        storage._connection.execute("""
            CREATE TRIGGER fail_checkpoint BEFORE UPDATE ON sales_checkpoints
            BEGIN SELECT RAISE(ABORT, 'disk write failure'); END;
        """)
        with pytest.raises(sqlite3.IntegrityError):
            storage.save_sales_page((sale("new"),), checkpoint(cursor=None, complete=True,
                                    watermark=NOW), now=NOW)
        assert [s.action_id for s in storage.list_sales(ADDRESS, now=NOW)] == ["a"]
        assert storage.get_sales_checkpoint("toncenter").cursor == "next"
        assert storage.get_sales_checkpoint("toncenter").watermark == NOW-3600


def test_legacy_checkpoint_schema_migrates_without_erasing_sales_or_filters(tmp_path):
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE sales_checkpoints (source TEXT PRIMARY KEY, "
                     "window_start INTEGER NOT NULL, window_end INTEGER NOT NULL, "
                     "cursor TEXT, complete INTEGER NOT NULL, updated_at INTEGER NOT NULL, "
                     "last_error TEXT)")
        conn.execute("INSERT INTO sales_checkpoints VALUES (?, ?, ?, ?, ?, ?, ?)",
                     ("toncenter", NOW-3600, NOW-3000, "asc-cursor", 0, NOW, None))
    with FilterStorage(path) as storage:
        state = storage.get_sales_checkpoint("toncenter")
        assert state.watermark is None
        assert state.cursor == "asc-cursor"
        storage.save_sales_page((sale(),), checkpoint(), now=NOW)
    with FilterStorage(path) as storage:
        assert storage.get_sales_checkpoint("toncenter").watermark == NOW-3600
        assert storage.list_sales(ADDRESS, now=NOW) == (sale(),)


@pytest.mark.parametrize("watermark", [-1, True, NOW+1, "123"])
def test_invalid_watermark_cannot_commit_a_page(watermark):
    with FilterStorage(":memory:") as storage:
        with pytest.raises(ValueError):
            storage.save_sales_page((sale(),), checkpoint(watermark=watermark), now=NOW)
        assert storage.list_sales(ADDRESS, now=NOW) == ()


def test_retention_age_and_global_cap_apply_in_same_transaction():
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page(tuple(sale(str(i), occurred_at=NOW-10001+i)
                                      for i in range(10001)), checkpoint(), now=NOW)
        rows = storage.list_sales(ADDRESS, now=NOW)
        assert len(rows) == 10000
        assert all(s.action_id != "0" for s in rows)
        # Read-time retention is enforced even if collection has since stopped.
        assert storage.list_sales(ADDRESS, now=NOW+30*86400) == ()


@pytest.mark.parametrize("change", [
    {"price_nano": -1}, {"price_nano": True}, {"occurred_at": True},
    {"nft_address": "fake"}, {"source": "other-source"},
])
def test_invalid_sale_cannot_advance_checkpoint(change):
    with FilterStorage(":memory:") as storage:
        with pytest.raises(ValueError):
            storage.save_sales_page((sale(**change),), checkpoint(), now=NOW)
        assert storage.get_sales_checkpoint("toncenter") is None


def test_future_and_expired_sales_are_not_eligible():
    with FilterStorage(":memory:") as storage:
        storage.save_sales_page((sale("old", occurred_at=NOW-30*86400-1),
                                 sale("future", occurred_at=NOW+1), sale()),
                                checkpoint(), now=NOW)
        assert [s.action_id for s in storage.list_sales(ADDRESS, now=NOW)] == ["a"]
