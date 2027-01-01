import sqlite3

import pytest

from bot.sources.news import NewsPost
from bot.storage.database import FilterStorage

NOW = 1798761600


def post(i, *, source="telegram", date=NOW, text="New gifts"):
    return NewsPost(source, i, date, text)


def page(store, posts, *, now=NOW):
    posts = tuple(posts)
    store.save_page(posts[0].source, posts, ("подарки",)*len(posts), now=now)


def snapshot(items=(("telegram", 2),), *, now=NOW):
    return {"text": "Original digest 🎁", "items": [list(i) for i in items],
            "buttons": [{"text": "Источник", "url": f"https://t.me/{s}/{i}"} for s, i in items],
            "created_at": now, "oldest_at": NOW}


def test_baseline_dedup_edit_and_local_chronology(tmp_path):
    path = tmp_path / "bot.db"
    with FilterStorage(path) as db:
        store = db.news
        page(store, [post(1)])
        assert store.candidates(now=NOW) == ()
        assert store.recent(now=NOW)[0]["text"] == "New gifts"
        page(store, [post(1, text="edited"), post(2, date=NOW-10), post(3)])
        assert [p["post_id"] for p in store.candidates(now=NOW)] == [2, 3]
        assert [p["post_id"] for p in store.recent(now=NOW)] == [3, 1, 2]
        assert next(s for s in store.states() if s["source"] == "telegram")["max_post_id"] == 3
    with FilterStorage(path) as db:
        page(db.news, [post(2), post(3)])
        assert len(db.news.candidates(now=NOW)) == 2


def test_source_attempts_fair_persistent_and_failure_does_not_initialize(tmp_path):
    path = tmp_path / "bot.db"
    with FilterStorage(path) as db:
        assert db.news.claim_source(now=NOW) == "telegram"
        db.news.fail_source("telegram", "HTTP429", now=NOW, retry_after=3600)
        assert not db.news.states()[0]["initialized"]
    with FilterStorage(path) as db:
        assert [db.news.claim_source(now=NOW) for _ in range(3)] == ["portals_community", "official_mrkt", "getgems"]
        assert db.news.claim_source(now=NOW+899) is None
        assert db.news.claim_source(now=NOW+900) == "portals_community"
        assert db.news.states()[0]["next_attempt"] == NOW+3600
        db.news.fail_source("telegram", "HTTP503", now=NOW, retry_after=1)
        assert db.news.states()[0]["next_attempt"] == NOW+3600


def test_pending_snapshot_survives_reopen_and_delivers_only_members_at_hour_gate(tmp_path):
    path = tmp_path / "bot.db"
    with FilterStorage(path) as db:
        page(db.news, [post(1)])
        page(db.news, [post(2), post(3)])
        saved = db.news.save_pending(snapshot())
        assert db.news.claim_delivery(saved, now=NOW)
        db.news.finish_delivery(saved, now=NOW, success=False, error="send failed")
    with FilterStorage(path) as db:
        page(db.news, [post(2, text="EDIT"), post(4)])
        assert db.news.pending() == saved
        assert not db.news.claim_delivery(saved, now=NOW+3599)
        assert not db.news.claim_delivery(saved, now=NOW-100)
        assert db.news.claim_delivery(saved, now=NOW+3600)
        db.news.finish_delivery(saved, now=NOW+3600, success=True)
        assert db.news.pending() is None
        assert [r["post_id"] for r in db.news.candidates(now=NOW+3600)] == [3, 4]
        assert db.news.delivery_state()["last_success"] == NOW+3600


def test_cap_protects_pending_and_pruned_ids_never_realert(tmp_path):
    path = tmp_path / "bot.db"
    with FilterStorage(path) as db:
        page(db.news, [post(1)])
        page(db.news, [post(2)])
        saved = db.news.save_pending(snapshot())
        page(db.news, [post(i) for i in range(3, 250)])
        rows = db._connection.execute("SELECT post_id FROM news_posts").fetchall()
        assert len(rows) == 201
        assert 2 in [r[0] for r in rows]
        assert db.news.pending() == saved
        assert db.news.delivery_state()["skipped_cap"] == 47
    with FilterStorage(path) as db:
        page(db.news, [post(3), post(4)])
        assert 3 not in [r["post_id"] for r in db.news.candidates(now=NOW)]
        assert db.news.delivery_state()["skipped_cap"] == 47


def test_unknown_future_dates_hidden_not_deleted_after_clock_rollback():
    with FilterStorage(":memory:") as db:
        page(db.news, [post(1)])
        page(db.news, [post(2, date=NOW+100), post(3, date=None)])
        assert not db.news.candidates(now=NOW)
        assert [p["post_id"] for p in db.news.recent(now=NOW)] == [1]
        db.news.expire(now=NOW-100000)
        assert [p["post_id"] for p in db.news.candidates(now=NOW+100)] == [2]
        assert db._connection.execute("SELECT COUNT(*) FROM news_posts").fetchone()[0] == 3


def test_expired_snapshot_and_old_posts_counted_once_but_kept_manually():
    with FilterStorage(":memory:") as db:
        page(db.news, [post(1)])
        page(db.news, [post(2)])
        db.news.save_pending(snapshot())
        db.news.expire(now=NOW+86400)
        assert db.news.pending() is not None
        db.news.expire(now=NOW+86401)
        assert db.news.pending() is None
        assert db.news.delivery_state()["skipped_age"] == 1
        db.news.expire(now=NOW+86402)
        assert db.news.delivery_state()["skipped_age"] == 1
        assert len(db.news.recent(now=NOW+86402)) == 2


def test_page_invalid_record_or_sql_failure_rolls_back_checkpoint_and_rows():
    with FilterStorage(":memory:") as db:
        page(db.news, [post(1)])
        with pytest.raises(ValueError):
            page(db.news, [post(2), post(-1)])
        assert db.news.states()[0]["max_post_id"] == 1
        db._connection.execute("CREATE TRIGGER reject_news BEFORE INSERT ON news_posts WHEN NEW.post_id=3 BEGIN SELECT RAISE(ABORT, 'test'); END")
        db._connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            page(db.news, [post(2), post(3)])
        assert db.news.states()[0]["max_post_id"] == 1
        assert len(db.news.recent(now=NOW)) == 1


def test_invalid_snapshot_membership_or_url_rejected_and_text_bounded():
    with FilterStorage(":memory:") as db:
        page(db.news, [post(1)])
        page(db.news, [post(2, text="🎁"*2000)])
        assert len(db.news.recent(now=NOW)[0]["text"].encode("utf-16-le")) // 2 <= 2000
        for invalid in (snapshot((("telegram", 99),)), snapshot((("evil", 2),)), snapshot((("telegram", 2),)*6)):
            with pytest.raises(ValueError):
                db.news.save_pending(invalid)
        bad = snapshot()
        bad["buttons"][0]["url"] = "https://evil.test"
        with pytest.raises(ValueError):
            db.news.save_pending(bad)


def test_existing_filters_lot_outbox_and_sales_schema_preserved(tmp_path):
    path = tmp_path / "old.db"
    with FilterStorage(path) as db:
        saved = db.add_filter("Test")
        old = {r["name"]: r["sql"] for r in db._connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'news_%'")}
    with FilterStorage(path) as db:
        assert db.get_filter(saved.id).collection == "Test"
        assert {r["name"]: r["sql"] for r in db._connection.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'news_%'")} == old
