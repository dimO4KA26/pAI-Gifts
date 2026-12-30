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
