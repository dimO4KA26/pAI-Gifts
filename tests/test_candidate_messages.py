"""Visible comparisons and persistent, bounded Telegram snapshots."""
from dataclasses import replace
from datetime import datetime, timezone
import json

import pytest

from bot.services.gem_scoring import score_lot
from bot.services.scanner_service import ScanHit, ScanResult, format_scan_hit, format_scan_result, ScannerService
from bot.services.candidate_ranking import compare_listing
from bot.services.candidate_history import read_local_history
from bot.services.notification_service import NotificationService
from bot.sources.models import Attribute, SearchResult
from bot.sources.exceptions import SourceError
from bot.storage.database import FilterStorage
from tests.test_candidate_ranking import ADDRESS, TON, lot
from tests.test_candidate_context import NOW, WHEN, save_history
from tests.test_scanner import scanner_source
from tests.test_notifications import FakeSender


def units(text):
    return len(text.encode("utf-16-le")) // 2


def make_hit(*, symbol="Moon", price=8*TON, history=None):
    subject = lot(price=price, marketplace="PORTALS")
    pair = lot("pair", 10*TON, marketplace="MRKT", number=102, symbol=symbol)
    return ScanHit(subject, score_lot(subject), comparison=compare_listing(subject, (pair,)),
                   history=history, observed_at=NOW, scope_viewed=40, scope_unique=39, scope_capped=True)


@pytest.mark.parametrize("symbol,label", [("Moon", "точное совпадение по атрибутам, номер может отличаться"),
                                         (None, "сравнение по модель+фон, символ отличается или неизвестен")])
def test_two_level_label_both_markets_and_price_gap_are_visible(symbol, label):
    text = format_scan_hit(make_hit(symbol=symbol)).text
    assert "на 20% дешевле альтернативы (8 TON на PORTALS против 10 TON на MRKT)" in text
    assert label in text
    assert "альтернатива искалась только в охвате до 100 лотов" in text
    assert "40" in text and "маржа неизвестна" in text


def test_local_history_keeps_source_dates_range_age_and_never_net(tmp_path):
    with FilterStorage(tmp_path / "history.db") as storage:
        save_history(storage)
        history = read_local_history(storage, ADDRESS, now=NOW)
    text = format_scan_hit(make_hit(history=history)).text
    assert "TON Center v3" in text and "3" in text
    assert "7–11 TON" in text and "медиана 9 TON" in text
    assert "2023-11-14" in text and "600 с" in text
    assert "только этого NFT" in text and "не завершена" in text
    assert "маржа неизвестна" in text and "прибыль:" not in text.lower()


def test_empty_history_still_discloses_unfinished_local_scan(tmp_path):
    with FilterStorage(tmp_path / "empty.db") as storage:
        save_history(storage)
        history = read_local_history(storage, "0:"+"cd"*32, now=NOW)
    text = format_scan_hit(make_hit(history=history)).text
    assert "не означает отсутствия продаж" in text
    assert "пагинация не завершена" in text


@pytest.mark.parametrize("price,label", [(10*TON, "цены равны"), (12*TON, "дороже альтернативы")])
def test_equal_and_negative_gap_not_called_discount(price, label):
    text = format_scan_hit(make_hit(price=price)).text
    assert label in text and "дешевле альтернативы" not in text


def test_no_comparison_is_unknown_not_zero_and_tiny_gap_not_zero_discount():
    text = format_scan_hit(replace(make_hit(), comparison=None)).text
    assert "Нет данных" in text and "пары" in text and "0%" not in text
    tiny = format_scan_hit(make_hit(price=10*TON-1)).text
    assert "<0.01%" in tiny


def test_alternative_number_and_bounded_listing_identifier_are_visible():
    hit = make_hit()
    reference = replace(hit.comparison.alternative, external_id="reference-id-" + "🎁"*10000)
    hit = replace(hit, comparison=replace(hit.comparison, alternative=reference))
    text = format_scan_hit(hit).text
    assert "#102" in text and "reference-id-" in text
    assert units(text) <= 3000 and "маржа неизвестна" in text


@pytest.mark.parametrize("exponent", [40, 200, 1000])
def test_source_accepted_extreme_percentage_returns_bounded_scan_reply(exponent):
    from bot.sources.parsing import parse_nanotons_strict

    subject = lot(price=parse_nanotons_strict("1" + "0"*exponent), marketplace="PORTALS")
    alternative = lot("tiny", 1, number=102, marketplace="PORTALS")
    scanner = ScannerService(scanner_source([subject, alternative]),
                             image_fetcher=lambda _: None, now_provider=lambda: WHEN)
    reply = scanner.scan_reply("Xmas Stocking")
    assert "#101" in reply.text and "дороже альтернативы" in reply.text
    assert ">1000000%" in reply.text and "маржа неизвестна" in reply.text
    assert units(reply.text) <= 4096


def test_emoji_names_never_cut_history_provenance_or_margin_and_buttons_match(tmp_path):
    with FilterStorage(tmp_path / "history.db") as storage:
        save_history(storage)
        history = read_local_history(storage, ADDRESS, now=NOW)
    hit = make_hit(history=history)
    huge = replace(hit, lot=replace(hit.lot, model=Attribute("🎁"*10000), backdrop=Attribute("🦄"*10000)),
                   assessment=replace(hit.assessment, reasons=("🎁"*10000,)))
    text = format_scan_hit(huge).text
    assert units(text) <= 3000 and "TON Center v3" in text and "маржа неизвестна" in text
    hits = tuple(replace(huge, lot=replace(huge.lot, external_id=str(i), number=100+i)) for i in range(5))
    result = ScanResult("Xmas Stocking", ("PORTALS",), hits, 40, 39, True, 2, 5, 20)
    reply = format_scan_result(result)
    assert units(reply.text) <= 4096
    assert 0 < len(reply.buttons) < 5
    for button in reply.buttons:
        assert f"#{button.url.rsplit('-', 1)[1]}" in reply.text
    assert "маржа неизвестна" in reply.text and "TON Center v3" in reply.text


def test_original_scan_snapshot_survives_reopen_and_lower_get_price(tmp_path):
    path = tmp_path / "outbox.db"
    subject = replace(lot(marketplace="PORTALS"), address=ADDRESS)
    reference = lot("reference", 10*TON, marketplace="MRKT", number=102)
    source = scanner_source([reference])
    expected_reference = {
        "marketplace": "MRKT", "external_id": "reference", "number": 102,
        "price_nano": 10*TON,
    }
    with FilterStorage(path) as storage:
        save_history(storage)
        storage.add_scan_rule("Xmas Stocking", markets=("PORTALS", "MRKT"), max_price_nano=9*TON)
        scanner = ScannerService(source, storage, image_fetcher=lambda _: None, now_provider=lambda: WHEN)
        service = NotificationService(source, storage, scanner=scanner, now_provider=lambda: WHEN)
        assert service.run_cycle() == 0  # First indexing, no delivery.
        source.search_result = SearchResult([subject, reference], 2, 1, 1)
        assert service.run_cycle() == 0  # No sender: persist the snapshot.
        assert len(storage.list_pending_notifications()) == 1
        payload = json.loads(storage.list_pending_notifications()[0]["payload"])
        assert payload["comparison_reference"] == expected_reference
    source.search_error = SourceError("offline scan")
    source.lots[("PORTALS", "subject")] = replace(subject, price_nano=7*TON)
    later = datetime.fromtimestamp(NOW+60, timezone.utc)
    sender = FakeSender()
    with FilterStorage(path) as storage:
        payload = json.loads(storage.list_pending_notifications()[0]["payload"])
        assert payload["comparison_reference"] == expected_reference
        service = NotificationService(source, storage, sender, now_provider=lambda: later)
        assert service.run_cycle() == 0  # New GET price gets its own generation.
        payload = json.loads(storage.list_pending_notifications()[0]["payload"])
        assert payload["comparison_reference"] == expected_reference
        assert service.run_cycle() == 1
        text = sender.messages[0][0]
        assert "GET-цена: 7 TON" in text and "Исходный снимок" in text
        assert "8 TON на PORTALS против 10 TON на MRKT" in text
        assert "reference" in text and "#102" in text
        assert "TON Center v3" in text and "2023-11-14" in text
        assert "без истории продаж" not in text
        assert "маржа неизвестна" in text and units(text) <= 4096
