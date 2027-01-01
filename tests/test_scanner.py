"""Сканер находок PORTALS: отбор, кэш цветов, правила, уведомления, markets.

Всё на фейковом источнике и временной SQLite, без сети и без Telegram.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from bot.services.access import AccessPolicy
from bot.services.gem_scoring import rgb_to_tuple
from bot.services.gift_service import GiftService
from bot.services.errors import SearchCommandError
from bot.services.message_router import MessageRouter
from bot.services.notification_service import NotificationService, NotificationSettings
from bot.services.scanner_service import (
    SCAN_DISCLAIMER,
    ScanOptions,
    ScannerService,
    options_from_rule,
    fetch_image_bytes,
    parse_scan_command,
    validate_image_url,
)
from bot.sources.base import SearchFilters
from bot.sources.models import Attribute, Collection, CollectionAttributes, Lot, SearchResult
from bot.storage.database import FilterStorage
from tests.conftest import json_response, make_source
from tests.fakes import FakeGiftSource, make_lot

OWNER = 4242
NOW = datetime(2026, 12, 29, 12, 0, tzinfo=timezone.utc)
TON = 1_000_000_000


def pack(r: int, g: int, b: int) -> int:
    return (r << 16) | (g << 8) | b


def scanner_source(lots) -> FakeGiftSource:
    attributes = CollectionAttributes(
        name="Xmas Stocking",
        models=[
            Attribute(
                name="RareRed",
                rarity_per_mille=5,
                image_url="https://cdn.thermos.gifts/models/rare-red.png",
                count=10,
                floor_nano=10 * TON,
            ),
            Attribute(
                name="RedModel",
                rarity_per_mille=500,
                image_url="https://cdn.thermos.gifts/models/red-model.png",
                count=90,
            ),
            Attribute(
                name="Common",
                rarity_per_mille=500,
                image_url="https://cdn.thermos.gifts/models/common.png",
                count=900,
                floor_nano=6 * TON,
            ),
        ],
        backdrops=[
            Attribute(
                name="Onyx",
                rarity_per_mille=10,
                center_color=pack(16, 16, 16),
                edge_color=0,
                floor_nano=8 * TON,
            ),
            Attribute(
                name="Reds",
                rarity_per_mille=500,
                center_color=pack(200, 30, 30),
                edge_color=pack(90, 5, 5),
            ),
            Attribute(
                name="Bright",
                rarity_per_mille=900,
                center_color=pack(255, 240, 200),
                edge_color=pack(255, 255, 255),
            ),
        ],
        symbols=[],
    )
    return FakeGiftSource(
        collections=[Collection(name="Xmas Stocking")],
        attributes={"Xmas Stocking": attributes},
        search_result=SearchResult(items=lots, count=len(lots), page=1, pages=1),
        lots={(lot.marketplace, lot.external_id): lot for lot in lots},
    )


def default_lots():
    return [
        make_lot(
            marketplace="PORTALS", external_id="rare", price_nano=5 * TON,
            model="RareRed", backdrop="Onyx", number=777,
        ),
        make_lot(
            marketplace="PORTALS", external_id="mono", price_nano=9 * TON,
            model="RedModel", backdrop="Reds", number=124569,
        ),
        make_lot(
            marketplace="PORTALS", external_id="darkonly", price_nano=9 * TON,
            model="Common", backdrop="Onyx", number=124570,
        ),
        make_lot(
            marketplace="PORTALS", external_id="plain", price_nano=9 * TON,
            model="Common", backdrop="Bright", number=124571,
        ),
        make_lot(
            marketplace="MRKT", external_id="foreign", price_nano=1 * TON,
            model="RareRed", backdrop="Onyx", number=777,
        ),
    ]


COLORS_BY_BYTES = {
    b"red-model": (195, 28, 28),
    b"rare-red": (255, 0, 0),
    b"common": (255, 200, 100),
}
BYTES_BY_URL_MARKER = {
    "red-model": b"red-model",
    "rare-red": b"rare-red",
    "common": b"common",
}


def make_scanner(tmp_path, source, *, fetcher=None, extractor=None):
    storage = FilterStorage(tmp_path / "bot.db")
    calls: list[str] = []

    def counting_fetcher(url: str):
        calls.append(url)
        for marker, payload in BYTES_BY_URL_MARKER.items():
            if marker in url:
                return payload
        return None

    scanner = ScannerService(
        source,
        storage,
        image_fetcher=fetcher or counting_fetcher,
        color_extractor=extractor or (lambda data: COLORS_BY_BYTES.get(data)),
    )
    return scanner, storage, calls


def hit_ids(result) -> list[str]:
    return [hit.lot.external_id for hit in result.hits]


class TestRunScan:
    def test_default_markets_portals_and_at_least_one_rule(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(tmp_path, source)
        try:
            result = scanner.run_scan(ScanOptions(collection="Xmas Stocking"))
        finally:
            storage.close()
        assert source.search_calls[-1].markets == ["PORTALS"]
        assert source.search_calls[-1].per_page == 20
        assert "foreign" not in hit_ids(result)  # чужой маркет отброшен локально
        assert "plain" not in hit_ids(result)  # ни одного правила не сработало
        assert set(hit_ids(result)) == {"rare", "mono", "darkonly"}

    def test_user_filters_are_anded(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(tmp_path, source)
        try:
            mono = scanner.run_scan(
                ScanOptions(collection="Xmas Stocking", require_monochrome=True)
            )
            assert hit_ids(mono) == ["mono"]

            rare = scanner.run_scan(
                ScanOptions(collection="Xmas Stocking", require_rare_model=True)
            )
            assert hit_ids(rare) == ["rare"]

            number = scanner.run_scan(
                ScanOptions(collection="Xmas Stocking", require_nice_number=True)
            )
            assert hit_ids(number) == ["rare"]

            dark = scanner.run_scan(
                ScanOptions(collection="Xmas Stocking", require_dark_backdrop=True)
            )
            assert set(hit_ids(dark)) == {"rare", "darkonly"}

            capped = scanner.run_scan(
                ScanOptions(collection="Xmas Stocking", max_price_nano=6 * TON)
            )
            assert hit_ids(capped) == ["rare"]

            discounted = scanner.run_scan(
                ScanOptions(
                    collection="Xmas Stocking",
                    min_discount_model_pct=Decimal("40"),
                )
            )
            assert hit_ids(discounted) == ["rare"]
        finally:
            storage.close()

    def test_other_market_only_on_explicit_request(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(tmp_path, source)
        try:
            result = scanner.run_scan(
                ScanOptions(collection="Xmas Stocking", markets=("MRKT",))
            )
        finally:
            storage.close()
        assert source.search_calls[-1].markets == ["MRKT"]
        assert hit_ids(result) == ["foreign"]

    def test_model_color_cached_in_sqlite_and_fetched_once(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, calls = make_scanner(tmp_path, source)
        try:
            scanner.run_scan(ScanOptions(collection="Xmas Stocking"))
            first_calls = list(calls)
            assert first_calls  # картинки действительно качались
            assert len(first_calls) == len(set(first_calls))  # по разу на модель
            cached = storage.get_cached_model_color("Xmas Stocking", "RedModel")
            assert cached == (195, 28, 28)
            assert storage.get_cached_model_color("xmas stocking", "redmodel") == cached

            scanner.run_scan(ScanOptions(collection="Xmas Stocking"))
            assert calls == first_calls  # второй скан: ноль скачиваний
        finally:
            storage.close()

    def test_failed_image_download_is_graceful_fallback(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(
            tmp_path, source, fetcher=lambda url: None
        )
        try:
            result = scanner.run_scan(ScanOptions(collection="Xmas Stocking"))
            # Редкость/номер/тёмный фон продолжают работать без картинки.
            assert "rare" in hit_ids(result)
            rare_hit = next(h for h in result.hits if h.lot.external_id == "rare")
            assert rare_hit.assessment.rare_model is True
            assert storage.count_model_colors() == 0  # неудача не кэшируется
        finally:
            storage.close()

    def test_reasoning_and_sorting(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(tmp_path, source)
        try:
            result = scanner.run_scan(ScanOptions(collection="Xmas Stocking"))
        finally:
            storage.close()
        scores = [hit.score for hit in result.hits]
        assert scores == sorted(scores, reverse=True)
        rare_hit = next(h for h in result.hits if h.lot.external_id == "rare")
        assert any("редкая модель" in r for r in rare_hit.reasons)
        assert any("ниже floor модели на 50%" in r for r in rare_hit.reasons)


class TestImageFetchingValidation:
    def test_only_https_and_trusted_hosts(self):
        assert validate_image_url("https://cdn.thermos.gifts/a.png") is True
        assert validate_image_url("http://cdn.thermos.gifts/a.png") is False
        assert validate_image_url("https://evil.example/a.png") is False
        assert validate_image_url("https://user:pw@cdn.thermos.gifts/a.png") is False
        assert validate_image_url("https://cdn.thermos.gifts:8443/a.png") is False
        assert validate_image_url(None) is False

    def test_swap_coffee_only_exact_cdn_host_over_https(self):
        # Живой Thermos: иконки моделей и картинки лотов — https://cdn.swap.coffee/...
        assert validate_image_url("https://cdn.swap.coffee/models/icy-zebra.webp") is True
        # Поддомен именно этого нужного хоста тоже разрешается.
        assert validate_image_url("https://img.cdn.swap.coffee/a.webp") is True
        # Широкий домен swap.coffee целиком НЕ добавляли.
        assert validate_image_url("https://swap.coffee/a.webp") is False
        assert validate_image_url("https://evil-swap.coffee/a.webp") is False
        assert validate_image_url("https://evilcdn.swap.coffee/a.webp") is False
        # Только https: http на том же хосте отклоняется.
        assert validate_image_url("http://cdn.swap.coffee/a.webp") is False
        assert fetch_image_bytes("http://cdn.swap.coffee/a.webp") is None

    def test_extra_allowed_host(self):
        assert validate_image_url("https://cdn.example/a.png", allowed_hosts=("cdn.example",)) is True

    def test_fetch_rejects_before_network(self):
        # Без сети: невалидный адрес отклоняется до запроса.
        assert fetch_image_bytes("http://cdn.thermos.gifts/a.png") is None
        assert fetch_image_bytes("https://evil.example/a.png") is None
        assert fetch_image_bytes(None) is None


class TestParseScanCommand:
    def test_defaults(self):
        options = parse_scan_command("Xmas Stocking")
        assert options.collection == "Xmas Stocking"
        assert options.markets == ("PORTALS",)
        assert options.require_monochrome is False

    def test_all_options(self):
        options = parse_scan_command(
            "Xmas Stocking; до=10,5; скидка=15; маркет=MRKT; монохром; редкий; номер; тёмный"
        )
        assert options.max_price_nano == 10_500_000_000
        assert options.min_discount_model_pct == Decimal("15")
        assert options.markets == ("MRKT",)
        assert options.require_monochrome is True
        assert options.require_rare_model is True
        assert options.require_nice_number is True
        assert options.require_dark_backdrop is True

    def test_flag_can_be_turned_off(self):
        options = parse_scan_command("Xmas Stocking; монохром=нет")
        assert options.require_monochrome is False

    @pytest.mark.parametrize(
        "args",
        [
            "",
            "Xmas Stocking; неизвестный=1",
            "Xmas Stocking; простотак",
            "Xmas Stocking; скидка=сто",
            "Xmas Stocking; до=abc",
        ],
    )
    def test_invalid_commands_raise(self, args):
        with pytest.raises(SearchCommandError):
            parse_scan_command(args)


class TestStorageScanRulesAndColors:
    def test_scan_markets_survive_restart(self, tmp_path):
        path = tmp_path / "bot.db"
        source = scanner_source(default_lots())
        with FilterStorage(path) as storage:
            scanner = ScannerService(source, storage)
            rule = scanner.save_scan_rule(ScanOptions(
                collection="Xmas Stocking", markets=("MRKT", "GETGEMS"),
                max_price_nano=7 * TON, require_rare_model=True,
                min_discount_model_pct=Decimal("12.5"),
            ))
            assert rule.markets == ("GETGEMS", "MRKT")
        with FilterStorage(path) as storage:
            restored = storage.get_scan_rule(rule.id)
            assert restored == rule
            assert storage.list_scan_rules() == [rule]
            options = options_from_rule(restored)
            assert options.markets == ("GETGEMS", "MRKT")
            assert options.max_price_nano == 7 * TON
            assert options.require_rare_model is True
            assert options.min_discount_model_pct == Decimal("12.5")

    def test_legacy_scan_rules_migrate_without_losing_state(self, tmp_path):
        path = tmp_path / "legacy.db"
        # Real pre-PR-1 schema, not the current production CREATE statement.
        with sqlite3.connect(path) as connection:
            connection.execute("""
                CREATE TABLE scan_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    collection TEXT NOT NULL, max_price_nano INTEGER,
                    require_monochrome INTEGER NOT NULL DEFAULT 0,
                    require_rare_model INTEGER NOT NULL DEFAULT 0,
                    require_nice_number INTEGER NOT NULL DEFAULT 0,
                    require_dark_backdrop INTEGER NOT NULL DEFAULT 0,
                    min_discount_model_pct TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    initialized INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL
                )
            """)
            connection.execute("""
                INSERT INTO scan_rules VALUES
                    (17, 'Xmas Stocking', 7000000000, 1, 1, 0, 1,
                     '12.5', 0, 1, '2026-12-30T12:00:00+00:00'),
                    (18, 'Xmas Stocking', NULL, 0, 0, 1, 0,
                     NULL, 1, 0, '2026-12-31T12:00:00+00:00')
            """)
        # Twice: the migration must be idempotent as well as additive.
        for _ in range(2):
            with FilterStorage(path) as storage:
                rules = storage.list_scan_rules()
                assert [rule.id for rule in rules] == [17, 18]
                assert [rule.markets for rule in rules] == [("PORTALS",), ("PORTALS",)]
                old = rules[0]
                assert old.enabled is False and old.initialized is True
                assert old.created_at == "2026-12-30T12:00:00+00:00"
                assert old.max_price_nano == 7 * TON
                assert old.require_monochrome and old.require_rare_model
                assert old.require_dark_backdrop and not old.require_nice_number
                assert old.min_discount_model_pct == Decimal("12.5")
                assert rules[1].enabled is True and rules[1].initialized is False

    def test_market_set_deduplication_reenables_only_matching_rule(self, tmp_path):
        scanner, storage, _calls = make_scanner(tmp_path, scanner_source([]))
        try:
            first = scanner.save_scan_rule(ScanOptions(
                collection="Xmas Stocking", markets=("MRKT", "GETGEMS"),
            ))
            other = scanner.save_scan_rule(ScanOptions(collection="Xmas Stocking"))
            assert other.id != first.id
            storage.initialize_scan_rule(first.id, [])
            storage.set_scan_rule_enabled(first.id, False)
            storage.set_scan_rule_enabled(other.id, False)
            duplicate = scanner.save_scan_rule(ScanOptions(
                collection=" xmas stocking ", markets=(" getgems ", "mrkt", "MRKT"),
            ))
            assert duplicate.id == first.id
            assert duplicate.markets == ("GETGEMS", "MRKT")
            assert duplicate.enabled and duplicate.initialized
            assert storage.get_scan_rule(other.id).enabled is False
            assert storage.count_scan_rules() == 2
        finally:
            storage.close()

    @pytest.mark.parametrize("markets", [(), [], "MRKT", ("",), ("MRKT", None)])
    def test_storage_rejects_invalid_market_lists(self, tmp_path, markets):
        with FilterStorage(tmp_path / "bot.db") as storage:
            with pytest.raises(ValueError):
                storage.add_scan_rule("Xmas Stocking", markets=markets)
            assert storage.count_scan_rules() == 0

    def test_model_colors_roundtrip_and_validation(self, tmp_path):
        storage = FilterStorage(tmp_path / "bot.db")
        try:
            assert storage.get_cached_model_color("X", "M") is None
            assert storage.set_cached_model_color("X", "M", (1, 2, 3)) == (1, 2, 3)
            assert storage.get_cached_model_color("X", "M") == (1, 2, 3)
            storage.set_cached_model_color("X", "M", (9, 9, 9))
            assert storage.get_cached_model_color("X", "M") == (9, 9, 9)
            assert storage.count_model_colors() == 1
            with pytest.raises(ValueError):
                storage.set_cached_model_color("X", "M", (256, 0, 0))
            with pytest.raises(ValueError):
                storage.set_cached_model_color("X", "M", (1.5, 0, 0))  # type: ignore[arg-type]
        finally:
            storage.close()

    def test_scan_rules_crud(self, tmp_path):
        storage = FilterStorage(tmp_path / "bot.db")
        try:
            rule = storage.add_scan_rule(
                "Xmas Stocking",
                max_price_nano=5 * TON,
                require_monochrome=True,
                min_discount_model_pct=Decimal("12.5"),
            )
            assert rule.require_monochrome is True
            assert rule.min_discount_model_pct == Decimal("12.5")
            assert rule.enabled is True
            assert rule.initialized is False
            assert storage.get_scan_rule(rule.id) == rule
            assert [r.id for r in storage.list_scan_rules()] == [rule.id]
            assert [r.id for r in storage.list_scan_rules(enabled_only=True)] == [rule.id]

            storage.set_scan_rule_enabled(rule.id, False)
            assert storage.list_scan_rules(enabled_only=True) == []
            assert storage.get_scan_rule(rule.id).enabled is False  # type: ignore[union-attr]

            storage.initialize_scan_rule(rule.id, [("PORTALS", "x1", 5 * TON)])
            assert storage.is_scan_rule_initialized(rule.id) is True

            assert storage.delete_scan_rule(rule.id) is True
            assert storage.get_scan_rule(rule.id) is None
            with pytest.raises(ValueError):
                storage.add_scan_rule("X", min_discount_model_pct=Decimal("100"))
            with pytest.raises(ValueError):
                storage.add_scan_rule("X", require_monochrome="yes")  # type: ignore[arg-type]
        finally:
            storage.close()

    def test_save_scan_rule_dedupes_and_reenables(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(tmp_path, source)
        try:
            options = ScanOptions(collection="Xmas Stocking", require_monochrome=True)
            first = scanner.save_scan_rule(options)
            second = scanner.save_scan_rule(options)
            assert first.id == second.id
            assert storage.count_scan_rules() == 1
            storage.set_scan_rule_enabled(first.id, False)
            third = scanner.save_scan_rule(options)
            assert third.id == first.id
            assert third.enabled is True
        finally:
            storage.close()


class FakeSender:
    def __init__(self) -> None:
        self.messages: list[tuple[str, tuple]] = []

    def send(self, text: str, buttons=()) -> bool:
        self.messages.append((text, buttons))
        return True


class TestScanNotifications:
    def test_price_rise_outside_scan_budget_is_still_observed(self, tmp_path):
        source = scanner_source([])
        scanner, storage, _calls = make_scanner(tmp_path, source, fetcher=lambda url: None)
        sender = FakeSender()
        service = NotificationService(
            source, storage, sender, now_provider=lambda: NOW, owner_id=OWNER, scanner=scanner,
        )
        scanner.save_scan_rule(ScanOptions(collection="Xmas Stocking", max_price_nano=10 * TON))
        results = []
        for price in (10, 8, 11, 9, 9):
            lot = make_lot(marketplace="PORTALS", external_id="volatile", price_nano=price * TON,
                           model="Common", backdrop="Onyx", number=777)
            source.search_result = SearchResult([lot], 1, 1, 1)
            source.lots[("PORTALS", "volatile")] = lot
            results.append(service.run_cycle())
        assert results == [0, 1, 0, 1, 0]
        storage.close()

    def test_restarted_scan_rule_uses_saved_markets_for_notifications(self, tmp_path):
        path = tmp_path / "bot.db"
        source = scanner_source([])
        with FilterStorage(path) as storage:
            ScannerService(source, storage).save_scan_rule(ScanOptions(
                collection="Xmas Stocking", markets=("MRKT", "GETGEMS"),
                require_dark_backdrop=True,
            ))
        with FilterStorage(path) as storage:
            scanner = ScannerService(source, storage, image_fetcher=lambda url: None)
            sender = FakeSender()
            service = NotificationService(
                source, storage, sender, settings=NotificationSettings(60, 10),
                now_provider=lambda: NOW, owner_id=OWNER, scanner=scanner,
            )
            assert service.run_cycle() == 0
            assert source.search_calls[-1].markets == ["GETGEMS", "MRKT"]
            newcomer = make_lot(
                marketplace="MRKT", external_id="new-mrkt", price_nano=4 * TON,
                model="Common", backdrop="Onyx", number=124572,
            )
            source.search_result = SearchResult(items=[newcomer], count=1, page=1, pages=1)
            source.lots[("MRKT", "new-mrkt")] = newcomer
            assert service.run_cycle() == 1
            assert source.search_calls[-1].markets == ["GETGEMS", "MRKT"]
            assert len(sender.messages) == 1
            assert "Находка на MRKT" in sender.messages[0][0]
            assert "интересный лот на MRKT;" in sender.messages[0][0]
            assert service.run_cycle() == 0

    def _service(self, tmp_path, lots, *, limit=10):
        source = scanner_source(lots)
        scanner, storage, _calls = make_scanner(tmp_path, source, fetcher=lambda url: None)
        # make_scanner создал свой storage; переиспользуем его же для сервиса.
        sender = FakeSender()
        service = NotificationService(
            source,
            storage,
            sender,
            settings=NotificationSettings(60, limit),
            now_provider=lambda: NOW,
            owner_id=OWNER,
            scanner=scanner,
        )
        return source, storage, sender, service

    def test_new_scan_hit_sent_once_with_disclaimer_and_button(self, tmp_path):
        initial = default_lots()
        source, storage, sender, service = self._service(tmp_path, initial)
        try:
            rule = storage.add_scan_rule("Xmas Stocking", require_dark_backdrop=True)
            assert service.run_cycle() == 0  # первая индексация — без отправок
            assert sender.messages == []
            assert storage.is_scan_rule_initialized(rule.id)

            newcomer = make_lot(
                marketplace="PORTALS", external_id="new-dark", price_nano=4 * TON,
                model="Common", backdrop="Onyx", number=124572,
            )
            source.search_result = SearchResult(
                items=[*initial, newcomer], count=len(initial) + 1, page=1, pages=1
            )
            source.lots[(newcomer.marketplace, newcomer.external_id)] = newcomer

            assert service.run_cycle() == 1
            assert len(sender.messages) == 1
            text, buttons = sender.messages[0]
            assert "Находка на PORTALS" in text
            assert SCAN_DISCLAIMER in text
            assert "тёмный фон" in text
            assert buttons and buttons[0].url == "https://t.me/nft/XmasStocking-124572"

            assert service.run_cycle() == 0  # дедупликация: повторно не шлём
            assert len(sender.messages) == 1
        finally:
            storage.close()

    def test_hourly_limit_is_shared_with_scan(self, tmp_path):
        initial = default_lots()
        source, storage, sender, service = self._service(tmp_path, initial, limit=1)
        try:
            storage.add_scan_rule("Xmas Stocking", require_dark_backdrop=True)
            storage.mark_sent(
                marketplace="PORTALS", external_id="other", price_nano=TON,
                sent_at_epoch=int(NOW.timestamp()),
            )
            assert service.run_cycle() == 0  # индексация
            newcomer = make_lot(
                marketplace="PORTALS", external_id="new-dark-2", price_nano=4 * TON,
                model="Common", backdrop="Onyx", number=124572,
            )
            source.search_result = SearchResult(
                items=[*initial, newcomer], count=len(initial) + 1, page=1, pages=1
            )
            source.lots[(newcomer.marketplace, newcomer.external_id)] = newcomer
            assert service.run_cycle() == 0  # лимит часа уже исчерпан
            assert sender.messages == []
        finally:
            storage.close()


class TestScanCommandViaRouter:
    def test_scan_reply_text_reasons_disclaimer_buttons(self, tmp_path):
        source = scanner_source(default_lots())
        scanner, storage, _calls = make_scanner(tmp_path, source)
        try:
            router = MessageRouter(
                AccessPolicy(str(OWNER)),
                GiftService(source),
                notification_service=None,
                scanner_service=scanner,
            )
            reply = router.handle_message_reply("/scan Xmas Stocking", OWNER)
        finally:
            storage.close()
        assert "Находки (PORTALS)" in reply.text
        assert "редкая модель" in reply.text
        assert SCAN_DISCLAIMER in reply.text
        assert "bid-orders" in reply.text
        assert any(b.url == "https://t.me/nft/XmasStocking-777" for b in reply.buttons)

    def test_scan_without_scanner_is_honest_unavailable(self):
        router = MessageRouter(AccessPolicy(str(OWNER)), GiftService(scanner_source([])))
        reply = router.handle_message_reply("/scan Xmas Stocking", OWNER)
        assert "недоступен" in reply.text


class TestThermosMarketsField:
    def test_search_body_uses_markets_and_drops_foreign_lots_locally(self):
        payload = {
            "items": [
                {
                    "marketplace": "MRKT", "external_id": "cheap-mrkt",
                    "collection": "Xmas Stocking", "price": "1000000000",
                },
                {
                    "marketplace": "PORTALS", "external_id": "portal-1",
                    "collection": "Xmas Stocking", "price": "5000000000",
                },
            ],
            "count": 2,
            "page": 1,
            "pages": 1,
        }
        source, recording, _clock = make_source([json_response(payload)])
        from bot.sources.base import Ordering

        result = source.search_lots(
            SearchFilters(markets=["PORTALS"], ordering=Ordering.PRICE_ASC)
        )
        body = json.loads(recording.requests[0].content.decode("utf-8"))
        assert body["markets"] == ["PORTALS"]
        assert "marketplaces" not in body
        assert [lot.external_id for lot in result.items] == ["portal-1"]

    def test_singular_marketplace_also_sent_as_markets_list(self):
        payload = {"items": [], "count": 0, "page": 1, "pages": 1}
        source, recording, _clock = make_source([json_response(payload)])
        source.search_lots(SearchFilters(marketplace="PORTALS"))
        body = json.loads(recording.requests[0].content.decode("utf-8"))
        assert body["markets"] == ["PORTALS"]
        assert "marketplaces" not in body
        assert rgb_to_tuple(0xFFFFFF) == (255, 255, 255)  # sanity: импорт работает
