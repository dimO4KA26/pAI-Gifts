"""Уведомления владельцу: только фейковые источник и отправитель, без сети/Telegram."""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import pytest

from bot.services.access import AccessPolicy
from bot.services.message_router import MessageRouter
from bot.services.notification_service import (
    DISCLAIMER,
    NotificationService,
    NotificationSettings,
)
from bot.sources.exceptions import SourceHTTPError, SourceNetworkError
from bot.sources.models import (
    BuyOrderLevel,
    BuyOrderResult,
    BuyOrderTop,
    Collection,
    SearchResult,
)
from bot.storage.database import FilterStorage
from tests.fakes import FakeGiftSource, make_lot

OWNER = 42
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)


class FakeSender:
    def __init__(self, result: bool = True) -> None:
        self.result = result
        self.messages: list[tuple[str, tuple]] = []

    def send(self, text: str, buttons=()) -> bool:
        self.messages.append((text, buttons))
        return self.result


def running_event_loop():
    import asyncio

    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever)
    thread.start()
    return loop, thread


def stop_event_loop(loop, thread, sender=None):
    import asyncio

    if sender is not None:
        asyncio.run_coroutine_threadsafe(sender.drain_pending(), loop).result(2)
    loop.call_soon_threadsafe(loop.stop)
    thread.join(2)
    loop.close()


class Clock:
    def __init__(self, value: datetime) -> None:
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value = datetime.fromtimestamp(self.value.timestamp() + seconds, timezone.utc)


def storage(tmp_path) -> FilterStorage:
    return FilterStorage(tmp_path / "bot.db")


def source_for(lots, *, collections=None, bid=None):
    return FakeGiftSource(
        search_result=SearchResult(items=lots, count=len(lots), page=1, pages=1),
        collections=collections or [],
        buy_order_result=bid or BuyOrderResult(levels=[]),
        lots={(lot.marketplace, lot.external_id): lot for lot in lots},
    )


def pair(cheap_id="cheap", cheap_price=7_000_000_000, model="Snow", number=1):
    cheap = make_lot(external_id=cheap_id, price_nano=cheap_price, model=model, number=number)
    expensive = make_lot(
        external_id="next-" + cheap_id, price_nano=10_000_000_000, model=model, number=number + 100
    )
    return cheap, expensive


def replace_source(svc, source):
    svc._source = source
    svc._filters._source = source


def service(source, db, sender, *, limit=10, clock=None, now=NOW):
    return NotificationService(
        source,
        db,
        sender,
        settings=NotificationSettings(60, limit),
        now_provider=clock or (lambda: now),
        owner_id=OWNER,
    )


def initialized_service(tmp_path, lots, *, sender=None):
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = sender or FakeSender()
    svc = service(source_for(lots), db, sender)
    svc.run_cycle()  # первичная индексация
    return db, svc, sender


def test_first_check_only_indexes_new_filter(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender)
    assert svc.run_cycle() == 0
    assert sender.messages == []
    assert db.is_filter_initialized(1)
    assert db.count_seen_lots() == 2


def test_cycle_timing_measures_work_and_start_interval_not_wall_clock(tmp_path):
    from tests.conftest import FakeClock

    timer = FakeClock(start=0)
    wall = Clock(NOW)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    source = source_for([])
    search = source.search_lots

    def slow_search(filters):
        timer.advance(7)
        wall.advance(-100)  # NTP changes must not distort duration
        return search(filters)

    source.search_lots = slow_search
    svc = NotificationService(source, db, FakeSender(), now_provider=wall,
                              cycle_clock=timer.clock)
    assert svc.status_snapshot().last_cycle_seconds is None
    svc.run_cycle()
    assert svc.status_snapshot().last_cycle_seconds == 7
    assert svc.status_snapshot().last_start_interval_seconds is None
    timer.advance(60)
    svc.run_cycle()
    snap = svc.status_snapshot()
    assert snap.last_cycle_seconds == 7
    assert snap.last_start_interval_seconds == 67
    assert snap.interval_seconds == 60
    assert "Длительность последнего цикла: 7.0 с" in svc.status()
    assert "Фактический интервал запусков: 67.0 с" in svc.status()
    svc.pause()
    timer.advance(500)
    svc.run_cycle()
    assert svc.status_snapshot() == snap.__class__(**{**snap.__dict__, "paused": True})


def test_failed_cycle_records_duration_without_success_or_overlapping_measurement(tmp_path):
    from tests.conftest import FakeClock

    timer = FakeClock(start=0)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    source = source_for([])
    svc = NotificationService(source, db, FakeSender(), now_provider=lambda: NOW,
                              cycle_clock=timer.clock)

    def failed_search(filters):
        timer.advance(3)
        assert svc.run_cycle() == 0  # nested/overlapping cycle is not a start
        timer.advance(4)
        raise SourceNetworkError("offline")

    source.search_lots = failed_search
    svc.run_cycle()
    snap = svc.status_snapshot()
    assert snap.last_cycle_seconds == 7
    assert snap.last_start_interval_seconds is None
    assert snap.last_success_msk is None
    assert "offline" in snap.last_error


def test_queue_oldest_age_is_visible_after_restart_without_running_cycle(tmp_path):
    clock = Clock(NOW)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    svc = service(source_for([]), db, FakeSender(), limit=1, clock=clock)
    svc.run_cycle()
    db.mark_sent(marketplace="OTHER", external_id="budget", price_nano=1,
                 sent_at_epoch=int(NOW.timestamp()))
    replace_source(svc, source_for(pair("queued")))
    assert svc.run_cycle() == 0
    db.close()
    clock.advance(90)
    with FilterStorage(tmp_path / "bot.db") as reopened:
        restarted = service(source_for([]), reopened, FakeSender(), clock=clock)
        assert restarted.status_snapshot().oldest_pending_age_seconds == 90
        assert "Самый старый кандидат в очереди: 90 с" in restarted.status()
        assert reopened.notification_queue_status() == (1, 0)


def test_alert_observation_and_get_times_are_not_send_or_formatting_times(tmp_path):
    clock = Clock(NOW)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    sender = FakeSender()
    svc = service(source_for([]), db, sender, clock=clock)
    svc.run_cycle()
    source = source_for(pair())
    original_collections, original_get = source.list_collections, source.get_lot

    def slow_collections():
        clock.advance(30)
        return original_collections()

    def slow_get(market, external):
        clock.advance(5)
        return original_get(market, external)

    source.list_collections, source.get_lot = slow_collections, slow_get
    replace_source(svc, source)
    assert svc.run_cycle() == 1
    text = sender.messages[0][0]
    assert "Наблюдение ботом (UTC): 2026-12-29 12:00:00" in text
    assert "GET-проверка (UTC): 2026-12-29 12:00:35" in text
    assert "Возраст кандидата: 35 с" in text
    assert len(text.encode("utf-16-le")) // 2 <= 4096


def test_unknown_model_pairs_are_excluded_from_automatic_notifications(tmp_path):
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    unknown_a = make_lot(external_id="unknown-a", number=1, model=None, price_nano=6_000_000_000)
    unknown_b = make_lot(external_id="unknown-b", number=2, model=None, price_nano=10_000_000_000)
    sender = FakeSender()
    svc = service(source_for([unknown_a, unknown_b]), db, sender)
    svc.run_cycle()
    newer_a = make_lot(external_id="new-unknown-a", number=3, model=None, price_nano=5_000_000_000)
    newer_b = make_lot(external_id="new-unknown-b", number=4, model=None, price_nano=9_000_000_000)
    replace_source(svc, source_for([newer_a, newer_b, unknown_a, unknown_b]))
    assert svc.run_cycle() == 0
    assert sender.messages == []


def test_foreign_collection_pairs_are_excluded_from_automatic_notifications(tmp_path):
    db = storage(tmp_path)
    saved = db.add_filter("Xmas Stocking")
    foreign_a = make_lot(collection="Lol Pop", external_id="foreign-a", number=1, price_nano=5_000_000_000)
    foreign_b = make_lot(collection="Lol Pop", external_id="foreign-b", number=2, price_nano=9_000_000_000)
    target = make_lot(external_id="target", number=3, price_nano=6_000_000_000)
    svc = service(source_for([foreign_a, foreign_b, target]), db, FakeSender())
    deals = svc._find_unseen_deals(saved, [foreign_a, foreign_b, target])  # noqa: SLF001
    assert deals == []


def test_second_check_sends_new_lot_and_price_drop_only(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    # Новый лот дешевле уже известного.
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    replace_source(svc, source_for([newer, cheap, expensive, next_new]))
    assert svc.run_cycle() == 1
    assert len(sender.messages) == 1
    # Снижение цены того же нового лота — новое событие.
    dropped = make_lot(external_id="newer", price_nano=5_500_000_000, model="Snow", number=2)
    replace_source(svc, source_for([dropped, cheap, expensive, next_new]))
    assert svc.run_cycle() == 1
    assert len(sender.messages) == 2


def test_missing_or_changed_lot_is_not_sent(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    missing = source_for([newer, cheap, expensive, next_new])
    missing.lots.pop(("MRKT", "newer"))
    missing.get_lot_error = SourceHTTPError(404, "https://example.invalid", "gone")
    replace_source(svc, missing)
    assert svc.run_cycle() == 0
    assert not db.is_sent("MRKT", "newer", 6_000_000_000)
    changed = source_for([newer, cheap, expensive, next_new])
    changed.lots[("MRKT", "newer")] = make_lot(external_id="newer", price_nano=6_100_000_000, model="Snow", number=2)
    replace_source(svc, changed)
    assert svc.run_cycle() == 0
    assert sender.messages == []


def test_status_distinguishes_vanished_lot_from_get_network_failure(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    svc = service(source_for([cheap, expensive]), db, FakeSender())
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    missing = source_for([newer, cheap, expensive, next_new])
    missing.get_lot_error = SourceHTTPError(404, "https://example.invalid", "gone")
    replace_source(svc, missing)
    assert svc.run_cycle() == 0
    status = svc.status()
    assert "исчезнувших лотов (404) — 1" in status
    assert "сбоев 0" in status
    assert "Последняя ошибка: нет" in status

    changed = source_for([newer, cheap, expensive, next_new])
    changed.get_lot_error = SourceNetworkError("сеть оборвалась")
    replace_source(svc, changed)
    assert svc.run_cycle() == 0
    status = svc.status()
    assert "сбоев 1" in status
    assert "Последняя ошибка: нет" not in status
    assert "сеть оборвалась" in status


def test_status_reports_send_false_as_delivery_failure(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender(False)
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    replace_source(svc, source_for([newer, cheap, expensive, next_new]))
    assert svc.run_cycle() == 0
    status = svc.status()
    assert "Ошибок доставки: 1" in status
    assert "Последняя ошибка: нет" not in status
    assert "sender.send returned False" in status


def test_status_reports_three_get_failures(tmp_path):
    cheap, expensive = pair("base", 10_000_000_000, "Base", 1)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    svc = service(source_for([cheap, expensive]), db, FakeSender())
    svc.run_cycle()
    lots = [cheap, expensive]
    for index, model in enumerate(("One", "Two", "Three"), start=1):
        new, new_next = pair(f"new-{index}", 6_000_000_000, model, number=index * 2 + 1)
        lots.extend((new, new_next))
    broken = source_for(lots)
    broken.get_lot_error = SourceNetworkError("GET failed")
    replace_source(svc, broken)
    assert svc.run_cycle() == 0
    status = svc.status()
    assert "сбоев 3" in status
    assert "Последняя ошибка: нет" not in status
    assert status.count("GET new-") == 3


def test_failed_send_does_not_mark_sent(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender(False)
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    replace_source(svc, source_for([newer, cheap, expensive, next_new]))
    assert svc.run_cycle() == 0
    assert not db.is_sent("MRKT", "newer", 6_000_000_000)
    # Ошибка Telegram не фиксирует и seen_lots: лот останется новым.
    assert db.is_new_lot("MRKT", "newer", 6_000_000_000) is True
    sender.result = True
    assert svc.run_cycle() == 1
    assert db.is_sent("MRKT", "newer", 6_000_000_000)
    assert db.is_new_lot("MRKT", "newer", 6_000_000_000) is False


def test_price_sequence_and_manual_check_after_auto_notification(tmp_path):
    """К-02: 6→6→7→5→6 TON; следующий похожий лот — 10 TON."""
    ton = 1_000_000_000

    def source_at(price_ton: int):
        cheap, expensive = pair(cheap_price=price_ton * ton)
        return source_for([cheap, expensive])

    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_at(10), db, sender)
    # Первичная индексация при одинаковых ценах 10/10 не отправляет уведомление.
    assert svc.run_cycle() == 0

    results = []
    for index, price_ton in enumerate((6, 6, 7, 5, 6)):
        replace_source(svc, source_at(price_ton))
        results.append(svc.run_cycle())
        if index == 0:
            # После успешного автоуведомления ручной /check тот же лот не показывает.
            manual = svc._filters.check_filters("")  # noqa: SLF001 — общий сервис
            assert manual.deals == ()
            assert "новых выгодных лотов не найдено" in manual

    assert results == [1, 0, 0, 1, 0]
    assert len(sender.messages) == 2
    assert db.is_sent("MRKT", "cheap", 6 * ton)
    assert db.is_sent("MRKT", "cheap", 5 * ton)


def test_hour_limit_survives_reopen(tmp_path):
    a, a_next = pair("a", 6_000_000_000, "Snow", 1)
    b, b_next = pair("b", 6_000_000_000, "Ice", 2)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    sender = FakeSender()
    clock = Clock(NOW)
    svc = service(source_for([a, a_next, b, b_next]), db, sender, limit=1, clock=clock)
    svc.run_cycle()
    # Два новых выгодных лота в разных группах; лимит — один.
    a2 = make_lot(external_id="a2", price_nano=5_000_000_000, model="Snow", number=3)
    b2 = make_lot(external_id="b2", price_nano=5_000_000_000, model="Ice", number=4)
    replace_source(svc, source_for([a2, a, a_next, b2, b, b_next]))
    assert svc.run_cycle() == 1
    assert db.count_sent_since(int(NOW.timestamp()) - 3600) == 1
    assert svc.run_cycle() == 0
    db.close()
    db2 = FilterStorage(tmp_path / "bot.db")
    svc2 = service(source_for([a2, a, a_next, b2, b, b_next]), db2, sender, limit=1, clock=clock)
    assert svc2.run_cycle() == 0
    clock.advance(3601)
    assert svc2.run_cycle() == 1


def test_every_observed_drop_including_a_previously_sent_price(tmp_path):
    ton = 1_000_000_000
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for(pair(cheap_price=10 * ton)), db, sender)
    assert svc.run_cycle() == 0
    results = []
    for price in (8, 10, 9, 9, 10, 8, 8):
        replace_source(svc, source_for(pair(cheap_price=price * ton)))
        results.append(svc.run_cycle())
    assert results == [1, 0, 1, 0, 0, 1, 0]
    assert len(sender.messages) == 3
    assert db.count_sent_since(int(NOW.timestamp()) - 3600) == 3


def test_outbox_survives_restart_and_search_page_omission(tmp_path):
    clock = Clock(NOW)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for(pair()), db, sender, limit=1, clock=clock)
    assert svc.run_cycle() == 0
    db.mark_sent(marketplace="OTHER", external_id="budget", price_nano=1,
                 sent_at_epoch=int(NOW.timestamp()))
    candidate, expensive = pair("queued", 6_000_000_000, number=7)
    replace_source(svc, source_for([candidate, expensive]))
    assert svc.run_cycle() == 0
    assert "В очереди: 1" in svc.status()
    db.close()
    clock.advance(3601)
    with FilterStorage(tmp_path / "bot.db") as reopened:
        source = source_for([])  # absent from search is NOT evidence of sale
        source.lots[(candidate.marketplace, candidate.external_id)] = candidate
        restarted = service(source, reopened, sender, limit=1, clock=clock)
        assert restarted.run_cycle() == 1
        assert "Возраст кандидата: 3601 с" in sender.messages[0][0]
        assert "задерж" in sender.messages[0][0].lower()
        assert "В очереди: 0" in restarted.status()
        assert restarted.run_cycle() == 0


def test_queue_expiry_is_explicit_not_a_sale(tmp_path):
    clock = Clock(NOW)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for(pair()), db, sender, limit=1, clock=clock)
    svc.run_cycle()
    db.mark_sent(marketplace="OTHER", external_id="budget", price_nano=1,
                 sent_at_epoch=int(NOW.timestamp()))
    replace_source(svc, source_for(pair("queued", 6_000_000_000)))
    assert svc.run_cycle() == 0
    clock.advance(86401)
    assert svc.run_cycle() == 0
    assert sender.messages == []
    assert "истекло/отменено: 1" in svc.status()
    assert "не доказывает продажу" in svc.status()


def test_notification_reserves_utf16_space_for_age_and_disclaimer(tmp_path):
    db = storage(tmp_path)
    model = "😀" * 2500
    db.add_filter("Xmas Stocking", model=model)
    sender = FakeSender()
    svc = service(source_for(pair(model=model)), db, sender)
    svc.run_cycle()
    replace_source(svc, source_for(pair("new", 6_000_000_000, model=model)))
    assert svc.run_cycle() == 1
    text = sender.messages[0][0]
    assert len(text.encode("utf-16-le")) // 2 <= 4096
    assert "Возраст кандидата:" in text
    assert "Маржа неизвестна" in text


def test_automatic_delivery_is_spaced_for_one_telegram_chat(tmp_path):
    times = []
    elapsed = [0.0]
    waits = []

    def wait(seconds):
        waits.append(seconds)
        elapsed[0] += seconds
        return False

    class TimedSender(FakeSender):
        def send(self, text, buttons=()):
            times.append(elapsed[0])
            return super().send(text, buttons)

    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    source = source_for([])
    svc = NotificationService(source, db, TimedSender(), now_provider=lambda: NOW,
                              delivery_clock=lambda: elapsed[0], delivery_wait=wait)
    svc.run_cycle()
    a, a_next = pair("a", model="Snow")
    b, b_next = pair("b", model="Ice", number=2)
    replace_source(svc, source_for([a, a_next, b, b_next]))
    assert svc.run_cycle() == 2
    assert times == [0.0, 1.0]
    assert waits == [1.0]


def test_outbox_revalidates_after_another_candidate_is_delivered_manually(tmp_path):
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    sender = FakeSender()
    svc = service(source_for([]), db, sender)
    svc.run_cycle()
    a, a_next = pair("a", model="Snow")
    b, b_next = pair("b", model="Ice", number=2)
    source = source_for([a, a_next, b, b_next])
    original_get = source.get_lot
    manually_delivered = []

    def get_with_manual_delivery(market, external):
        if external == "a":
            result = svc._filters.check_filters_for_delivery("")
            try:
                deals = result.included_deals(str(result))
                manually_delivered.extend(deal.subject.external_id for deal in deals)
                svc._filters.commit_deals(deals)
            finally:
                result.release_claims()
        return original_get(market, external)

    source.get_lot = get_with_manual_delivery
    replace_source(svc, source)
    assert svc.run_cycle() == 1
    assert manually_delivered == ["b"]
    assert len(sender.messages) == 1
    assert db.count_sent_since(0) == 1


def test_old_manual_acknowledgement_does_not_consume_new_same_price_event(tmp_path):
    ton = 1_000_000_000
    db, svc, sender = initialized_service(tmp_path, pair(cheap_price=10 * ton))
    replace_source(svc, source_for(pair(cheap_price=8 * ton)))
    result = svc._filters.check_filters_for_delivery("")
    deals = result.included_deals(str(result))
    assert len(deals) == 1
    try:
        replace_source(svc, source_for(pair(cheap_price=10 * ton)))
        assert svc.run_cycle() == 0
        replace_source(svc, source_for(pair(cheap_price=8 * ton)))
        assert svc.run_cycle() == 0  # old manual delivery still owns this price
        svc._filters.commit_deals(deals)
    finally:
        result.release_claims()
    assert svc.run_cycle() == 1
    assert len(sender.messages) == 1


def test_queued_event_keeps_overlapping_filter_after_original_is_deleted(tmp_path):
    from decimal import Decimal

    clock = Clock(NOW)
    db = storage(tmp_path)
    first = db.add_filter("Xmas Stocking", min_diff_percent=Decimal("10"))
    db.add_filter("Xmas Stocking", min_diff_percent=Decimal("15"))
    sender = FakeSender()
    svc = service(source_for([]), db, sender, limit=1, clock=clock)
    svc.run_cycle()
    db.mark_sent(marketplace="OTHER", external_id="budget", price_nano=1,
                 sent_at_epoch=int(NOW.timestamp()))
    candidate, comparator = pair("overlap", 6_000_000_000)
    replace_source(svc, source_for([candidate, comparator]))
    assert svc.run_cycle() == 0
    assert db.notification_queue_status() == (1, 0)
    db.delete_filter(first.id)
    db.close()
    clock.advance(3601)
    with storage(tmp_path) as reopened:
        source = source_for([])
        source.lots[(candidate.marketplace, candidate.external_id)] = candidate
        restarted = service(source, reopened, sender, limit=1, clock=clock)
        assert restarted.run_cycle() == 1
        assert len(sender.messages) == 1
        assert reopened.notification_queue_status() == (0, 0)


def test_get_price_drop_reconciles_durable_candidate_absent_from_search(tmp_path):
    from dataclasses import replace

    clock = Clock(NOW)
    db, svc, sender = initialized_service(tmp_path, pair(cheap_price=10_000_000_000))
    svc._now = clock
    candidate, comparator = pair(cheap_price=8_000_000_000)
    fresh = replace(candidate, price_nano=7_000_000_000)
    source = source_for([candidate, comparator])
    source.lots[(fresh.marketplace, fresh.external_id)] = fresh
    replace_source(svc, source)
    assert svc.run_cycle() == 0  # reconcile first; never send the obsolete price
    pending = db.list_pending_notifications()
    assert len(pending) == 1
    assert pending[0]["price_nano"] == 7_000_000_000
    clock.advance(11)
    missing_page = source_for([])
    missing_page.lots[(fresh.marketplace, fresh.external_id)] = fresh
    replace_source(svc, missing_page)
    assert svc.run_cycle() == 1
    assert "GET-цена: 7 TON" in sender.messages[0][0]
    assert "Исходный снимок" in sender.messages[0][0]
    assert "Возраст кандидата: 11 с" in sender.messages[0][0]
    assert svc.run_cycle() == 0


def test_get_price_rise_updates_baseline_for_later_drop(tmp_path):
    from dataclasses import replace

    db, svc, sender = initialized_service(tmp_path, pair(cheap_price=10_000_000_000))
    candidate, comparator = pair(cheap_price=8_000_000_000)
    source = source_for([candidate, comparator])
    source.lots[(candidate.marketplace, candidate.external_id)] = replace(
        candidate, price_nano=9_000_000_000,
    )
    replace_source(svc, source)
    assert svc.run_cycle() == 0
    assert db.observation_generation(candidate.marketplace, candidate.external_id, 9_000_000_000) is not None
    assert not db.is_new_lot(candidate.marketplace, candidate.external_id, 9_000_000_000)
    replace_source(svc, source_for([candidate, comparator]))
    assert svc.run_cycle() == 1
    assert len(sender.messages) == 1


@pytest.mark.parametrize("initial_age,get_delay,wait_delay,expected,reported_age", [
    (86390, 30, 0, 0, None),
    (86390, 0, 30, 0, None),
    (5, 30, 7, 1, 42),
])
def test_candidate_age_and_expiry_are_rechecked_after_get_and_send_wait(
    tmp_path, initial_age, get_delay, wait_delay, expected, reported_age,
):
    clock = Clock(NOW)
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    sender = FakeSender()
    svc = service(source_for([]), db, sender, limit=1, clock=clock)
    svc.run_cycle()
    db.mark_sent(marketplace="OTHER", external_id="budget", price_nano=1,
                 sent_at_epoch=int(NOW.timestamp()))
    candidate, comparator = pair()
    replace_source(svc, source_for([candidate, comparator]))
    assert svc.run_cycle() == 0
    clock.advance(initial_age)
    # Make budget available independently of the candidate's age.
    svc._settings = NotificationSettings(60, 2)
    source = source_for([])

    def slow_get(market, external):
        clock.advance(get_delay)
        return candidate

    def slow_wait(seconds):
        clock.advance(wait_delay)
        return False

    source.get_lot = slow_get
    replace_source(svc, source)
    svc._last_delivery_attempt = 0.0
    svc._delivery_clock = lambda: 0.0
    svc._delivery_wait = slow_wait
    assert svc.run_cycle() == expected
    assert len(sender.messages) == expected
    if expected:
        assert f"Возраст кандидата: {reported_age} с" in sender.messages[0][0]
    else:
        assert db.notification_queue_status() == (0, 1)


def test_cycles_do_not_overlap(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    started = threading.Event()
    release = threading.Event()

    class BlockingSource(FakeGiftSource):
        def search_lots(self, filters):
            started.set()
            release.wait(2)
            return super().search_lots(filters)

    src = BlockingSource(search_result=SearchResult([cheap, expensive], 2, 1, 1))
    svc = service(src, db, FakeSender())
    thread = threading.Thread(target=svc.run_cycle)
    thread.start()
    assert started.wait(2)
    assert svc.run_cycle() == 0
    release.set()
    thread.join(2)


def test_pause_during_get_prevents_send(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    last_success = svc._last_success  # noqa: SLF001
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    get_started = threading.Event()
    release_get = threading.Event()

    class BlockingGetSource(FakeGiftSource):
        def get_lot(self, marketplace, external_id):
            get_started.set()
            assert release_get.wait(2)
            return super().get_lot(marketplace, external_id)

    blocking = BlockingGetSource(
        search_result=SearchResult([newer, cheap, expensive, next_new], 4, 1, 1),
        lots={(lot.marketplace, lot.external_id): lot for lot in (newer, cheap, expensive, next_new)},
    )
    replace_source(svc, blocking)
    thread = threading.Thread(target=svc.run_cycle)
    thread.start()
    assert get_started.wait(2)
    svc.pause()
    release_get.set()
    thread.join(2)
    assert not thread.is_alive()
    assert sender.messages == []
    assert not db.is_sent("MRKT", "newer", 6_000_000_000)
    assert "Пауза: да" in svc.status()
    assert svc._last_success == last_success  # noqa: SLF001


def test_manual_check_and_auto_cycle_do_not_duplicate_during_get(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=777)
    get_started = threading.Event()
    release_get = threading.Event()

    class BlockingGetSource(FakeGiftSource):
        def get_lot(self, marketplace, external_id):
            if external_id == "newer":
                get_started.set()
                assert release_get.wait(2)
                assert not db._connection.in_transaction  # noqa: SLF001
            return super().get_lot(marketplace, external_id)

    lots = [newer, cheap, expensive, next_new]
    blocking = BlockingGetSource(
        search_result=SearchResult(lots, len(lots), 1, 1),
        lots={(lot.marketplace, lot.external_id): lot for lot in lots},
    )
    replace_source(svc, blocking)
    thread = threading.Thread(target=svc.run_cycle)
    thread.start()
    assert get_started.wait(2)
    router = MessageRouter(
        AccessPolicy(str(OWNER)),
        object(),
        svc._filters,  # noqa: SLF001 — тот же стор, но независимый сервис отбора
        svc,
    )
    manual = router.handle_message_reply("/check", OWNER)
    assert "#777 —" not in manual.text
    assert db.is_deal_claimed("MRKT", "newer", 6_000_000_000)
    manual.finish()
    release_get.set()
    thread.join(2)
    assert not thread.is_alive()
    assert len(sender.messages) == 1
    assert "#777" in sender.messages[0][0]
    assert db.is_sent("MRKT", "newer", 6_000_000_000)


def test_manual_claim_blocks_auto_until_manual_delivery(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender)
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=777)
    lots = [newer, cheap, expensive, next_new]
    replace_source(svc, source_for(lots))
    router = MessageRouter(
        AccessPolicy(str(OWNER)), object(), svc._filters, svc  # noqa: SLF001
    )
    manual = router.handle_message_reply("/check", OWNER)
    assert "#777 —" in manual.text
    assert svc.run_cycle() == 0
    assert sender.messages == []
    manual.deliver()
    manual.finish()
    assert db.is_sent("MRKT", "newer", 6_000_000_000) is False
    assert db.is_new_lot("MRKT", "newer", 6_000_000_000) is False
    assert svc.run_cycle() == 0
    assert sender.messages == []


def test_pause_resume_status_and_test_commands(tmp_path):
    db = storage(tmp_path)
    sender = FakeSender()
    svc = service(source_for([]), db, sender)
    router = MessageRouter(AccessPolicy(str(OWNER)), object(), db and None, svc)  # type: ignore[arg-type]
    assert "ТЕСТ" in router.handle_message("/test", OWNER)
    assert "ТЕСТ — данные условные" in router.handle_message("/test", OWNER)
    assert "паузу" in router.handle_message("/pause", OWNER)
    assert "Пауза: да" in router.handle_message("/status", OWNER)
    assert "возобновлена" in router.handle_message("/resume", OWNER)
    assert "Пауза: нет" in router.handle_message("/status", OWNER)
    assert "приватный" in router.handle_message("/status", 999)


def test_long_source_failure_warns_once(tmp_path):
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking")
    sender = FakeSender()
    src = source_for([])
    src.search_error = SourceNetworkError("нет сети")
    svc = service(src, db, sender)
    for _ in range(3):
        assert svc.run_cycle() == 0
    assert len(sender.messages) == 1
    assert "3 цикла" in sender.messages[0][0]
    svc.run_cycle()
    assert len(sender.messages) == 1
    src.search_error = None
    svc.run_cycle()
    src.search_error = SourceNetworkError("нет сети")
    for _ in range(3):
        svc.run_cycle()
    assert len(sender.messages) == 2


def test_search_pages_are_at_most_20(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    src = source_for([cheap, expensive])
    svc = service(src, db, FakeSender())
    svc.run_cycle()
    assert src.search_calls
    assert all(call.per_page <= 20 for call in src.search_calls)
    assert len(src.search_calls) <= 5


def test_notification_contains_msk_floor_bid_button_and_disclaimer(tmp_path):
    cheap, expensive = pair()
    bid = BuyOrderResult(
        levels=[],
        top=BuyOrderTop(price_nano=6_500_000_000, collection="Xmas Stocking", model=None),
    )
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(
        source_for([cheap, expensive], collections=[Collection("Xmas Stocking", floor_nano=8_000_000_000)], bid=bid),
        db,
        sender,
    )
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    replace_source(svc, source_for([newer, cheap, expensive, next_new], collections=[Collection("Xmas Stocking", floor_nano=8_000_000_000)], bid=bid))
    svc.run_cycle()
    text, buttons = sender.messages[-1]
    assert "МСК" in text
    assert "Floor коллекции: 8 TON" in text
    assert "на всю коллекцию" in text
    assert "Среди проверенных" in text
    assert "просмотрено 4 лотов" in text
    assert buttons and buttons[0].url.startswith("https://t.me/nft/")
    assert DISCLAIMER in text


def test_telegram_retry_after_is_respected_with_finite_retries():
    import asyncio

    from aiogram.exceptions import TelegramRetryAfter

    from bot.telegram.sender import TelegramNotificationSender

    class FakeBot:
        def __init__(self, failures: int) -> None:
            self.failures = failures
            self.calls = 0

        async def send_message(self, chat_id, text, **kwargs):
            self.calls += 1
            if self.calls <= self.failures:
                raise TelegramRetryAfter(object(), "flood", retry_after=0)
            return True

    bot = FakeBot(1)
    sender = TelegramNotificationSender(bot, OWNER, asyncio.new_event_loop())
    assert asyncio.run(sender._send("привет", ())) is True
    assert bot.calls == 2
    bot = FakeBot(10)
    sender = TelegramNotificationSender(bot, OWNER, asyncio.new_event_loop(), max_retries=2)
    assert asyncio.run(sender._send("привет", ())) is False
    assert bot.calls == 3


def test_hour_limit_prevents_extra_get_requests(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    sender = FakeSender()
    svc = service(source_for([cheap, expensive]), db, sender, limit=1)
    svc.run_cycle()
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    src = source_for([newer, cheap, expensive, next_new])
    replace_source(svc, src)
    db.mark_sent(marketplace="OTHER", external_id="old", price_nano=1, sent_at_epoch=int(NOW.timestamp()))
    assert svc.run_cycle() == 0
    assert src.get_lot_calls == []


def test_missing_sender_does_not_raise(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    svc = NotificationService(source_for([cheap, expensive]), db, None, settings=NotificationSettings(60, 10), now_provider=lambda: NOW, owner_id=OWNER)
    assert svc.run_cycle() == 0  # первичная индексация
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    replace_source(svc, source_for([newer, cheap, expensive, next_new]))
    assert svc.run_cycle() == 0


def test_one_filter_failure_does_not_stop_other_filters(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    db.add_filter("Xmas Stocking", model="Snow")
    db.add_filter("Other Collection")
    sender = FakeSender()

    class MixedSource(FakeGiftSource):
        def search_lots(self, filters):
            if filters.collection == "Xmas Stocking":
                raise SourceNetworkError("первый фильтр недоступен")
            return super().search_lots(filters)

    src = MixedSource(search_result=SearchResult([cheap, expensive], 2, 1, 1))
    svc = service(src, db, sender)
    assert svc.run_cycle() == 0
    assert db.is_filter_initialized(2)
    assert svc._last_error is not None


def test_bid_scope_marks_mismatched_attributes(tmp_path):
    cheap, expensive = pair()
    bid = BuyOrderResult(levels=[], top=BuyOrderTop(price_nano=6_500_000_000, model="Ice", symbol="Star"))
    db = storage(tmp_path)
    sender = FakeSender()
    svc = service(source_for([cheap, expensive], bid=bid), db, sender)
    saved = db.add_filter("Xmas Stocking", model="Snow")
    db.initialize_filter(saved.id, [(cheap.marketplace, cheap.external_id, cheap.price_nano), (expensive.marketplace, expensive.external_id, expensive.price_nano)])
    newer, next_new = pair("newer", 6_000_000_000, number=2)
    deal = svc._find_unseen_deals(saved, [newer, cheap, expensive, next_new])[0]
    text = svc._format(deal, NOW).text
    assert "модель=Ice" in text
    assert "символ=Star" in text
    assert "НЕ совпадает с лотом" in text


def test_notification_missing_top_with_levels_is_not_called_no_orders(tmp_path):
    cheap, expensive = pair()
    db = storage(tmp_path)
    saved = db.add_filter("Xmas Stocking", model="Snow")
    svc = service(source_for([cheap, expensive]), db, FakeSender())
    deal = svc._find_unseen_deals(saved, [cheap, expensive])[0]  # noqa: SLF001
    replace_source(
        svc,
        source_for(
            [cheap, expensive],
            bid=BuyOrderResult(
                top=None,
                levels=[BuyOrderLevel(price_nano=6_500_000_000)],
            ),
        ),
    )
    text = svc._format(deal, NOW).text  # noqa: SLF001
    assert "top не пришёл" in text
    assert "лучшую заявку не определяем" in text
    assert "Лучшая заявка на покупку: нет" not in text


def test_notification_partially_unknown_bid_attributes_are_honest(tmp_path):
    cheap, expensive = pair()
    cheap = make_lot(
        external_id=cheap.external_id,
        number=cheap.number,
        price_nano=cheap.price_nano,
        model="Snow",
        backdrop=None,
    )
    expensive = make_lot(
        external_id=expensive.external_id,
        number=expensive.number,
        price_nano=expensive.price_nano,
        model="Snow",
    )
    db = storage(tmp_path)
    saved = db.add_filter("Xmas Stocking", model="Snow")
    bid = BuyOrderResult(
        top=BuyOrderTop(price_nano=6_500_000_000, model="Snow", backdrop="Red"),
        levels=[],
    )
    svc = service(source_for([cheap, expensive], bid=bid), db, FakeSender())
    deal = svc._find_unseen_deals(saved, [cheap, expensive])[0]  # noqa: SLF001
    text = svc._format(deal, NOW).text  # noqa: SLF001
    assert "не подтверждено" in text
    assert "на этот подарок" not in text


def test_notification_unrestricted_known_bid_attribute_is_honest(tmp_path):
    cheap, expensive = pair()
    cheap = make_lot(
        external_id=cheap.external_id,
        number=cheap.number,
        price_nano=cheap.price_nano,
        model="Snow",
        backdrop="Red",
    )
    expensive = make_lot(
        external_id=expensive.external_id,
        number=expensive.number,
        price_nano=expensive.price_nano,
        model="Snow",
    )
    db = storage(tmp_path)
    saved = db.add_filter("Xmas Stocking", model="Snow")
    bid = BuyOrderResult(
        top=BuyOrderTop(price_nano=6_500_000_000, model="Snow"),
        levels=[],
    )
    svc = service(source_for([cheap, expensive], bid=bid), db, FakeSender())
    deal = svc._find_unseen_deals(saved, [cheap, expensive])[0]  # noqa: SLF001
    text = svc._format(deal, NOW).text  # noqa: SLF001
    assert "заявка не ограничена фон" in text
    assert "на этот подарок" not in text


def test_retry_after_wait_is_capped(monkeypatch):
    import asyncio

    from aiogram.exceptions import TelegramRetryAfter

    from bot.telegram.sender import TelegramNotificationSender

    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    class FakeBot:
        def __init__(self):
            self.calls = 0

        async def send_message(self, chat_id, text, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise TelegramRetryAfter(object(), "flood", retry_after=1000)
            return True

    bot = FakeBot()
    sender = TelegramNotificationSender(bot, OWNER, asyncio.new_event_loop(), max_retries=1)
    assert asyncio.run(sender._send("текст", ())) is True
    assert slept == [300.0]


def test_public_sender_send_returns_delivery_result():
    import asyncio

    from bot.telegram.sender import TelegramNotificationSender

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            return True

    loop, thread = running_event_loop()
    try:
        sender = TelegramNotificationSender(FakeBot(), OWNER, loop, timeout_seconds=1)
        assert sender.send("уведомление", ()) is True
    finally:
        stop_event_loop(loop, thread, sender)


def test_public_sender_send_false_from_telegram_is_not_success():
    import asyncio

    from bot.telegram.sender import TelegramNotificationSender

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            return False

    loop, thread = running_event_loop()
    try:
        sender = TelegramNotificationSender(FakeBot(), OWNER, loop, timeout_seconds=1)
        assert sender.send("уведомление", ()) is False
    finally:
        stop_event_loop(loop, thread, sender)


def test_public_sender_send_timeout_returns_false_and_cancels():
    import asyncio

    from bot.telegram.sender import TelegramNotificationSender

    started = threading.Event()

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            started.set()
            await asyncio.Event().wait()
            return True

    loop, thread = running_event_loop()
    try:
        sender = TelegramNotificationSender(FakeBot(), OWNER, loop, timeout_seconds=0.05)
        before = time.monotonic()
        assert sender.send("уведомление", ()) is False
        assert time.monotonic() - before < 1
        assert started.is_set()
        asyncio.run_coroutine_threadsafe(sender.drain_pending(), loop).result(2)
        assert not sender._pending_tasks  # noqa: SLF001
        assert not sender._future_tasks  # noqa: SLF001
    finally:
        sender.cancel_pending()
        stop_event_loop(loop, thread, sender)


def test_public_sender_cancel_pending_interrupts_active_send():
    import asyncio

    from bot.telegram.sender import TelegramNotificationSender

    started = threading.Event()

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            started.set()
            await asyncio.Event().wait()
            return True

    loop, thread = running_event_loop()
    sender = TelegramNotificationSender(FakeBot(), OWNER, loop, timeout_seconds=5)
    result = []
    try:
        worker = threading.Thread(target=lambda: result.append(sender.send("уведомление", ())))
        worker.start()
        assert started.wait(2)
        sender.cancel_pending()
        worker.join(2)
        assert not worker.is_alive()
        assert result == [False]
        assert sender.send("после закрытия", ()) is False
    finally:
        sender.cancel_pending()
        stop_event_loop(loop, thread, sender)


def test_sender_places_one_button_per_row():
    # Задача 9: отправитель уведомлений кладёт по одной кнопке в ряд —
    # так же, как handlers.py, а не все кнопки в один ряд.
    import asyncio

    from aiogram.types import InlineKeyboardMarkup

    from bot.services.links import Button
    from bot.telegram.sender import TelegramNotificationSender

    captured = {}

    class FakeBot:
        async def send_message(self, chat_id, text, **kwargs):
            captured["chat_id"] = chat_id
            captured["text"] = text
            captured["markup"] = kwargs.get("reply_markup")
            return True

    buttons = (
        Button(text="первая", url="https://t.me/nft/XmasStocking-1"),
        Button(text="вторая", url="https://t.me/nft/XmasStocking-2"),
    )
    sender = TelegramNotificationSender(FakeBot(), OWNER, asyncio.new_event_loop())
    assert asyncio.run(sender._send("уведомление", buttons)) is True

    markup = captured["markup"]
    assert isinstance(markup, InlineKeyboardMarkup)
    assert len(markup.inline_keyboard) == 2
    assert all(len(row) == 1 for row in markup.inline_keyboard)
    assert [row[0].text for row in markup.inline_keyboard] == ["первая", "вторая"]
    assert [row[0].url for row in markup.inline_keyboard] == [
        "https://t.me/nft/XmasStocking-1",
        "https://t.me/nft/XmasStocking-2",
    ]
