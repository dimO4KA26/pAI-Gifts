"""Real local SQLite history and scanner enrichment; no provider calls."""
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from bot.services.candidate_history import read_local_history
from bot.services.scanner_service import ScannerService, ScanOptions
from bot.sources.models import CompletedSale, SearchResult
from bot.storage.database import FilterStorage
from tests.test_candidate_ranking import ADDRESS, TON, lot
from tests.test_sales_storage import checkpoint
from tests.test_scanner import scanner_source
from tests.test_toncenter import friendly

NOW = 1700000000
WHEN = datetime.fromtimestamp(NOW, timezone.utc)


def save_history(storage):
    sales = tuple(CompletedSale("toncenter", "t", str(i), ADDRESS, p*TON, NOW-age)
                  for i, (p, age) in enumerate([(7, 5000), (9, 2000), (11, 600)]))
    storage.save_sales_page(sales, checkpoint(updated_at=NOW-5), now=NOW)


def test_local_history_has_exact_address_values_dates_and_unknown_market(tmp_path):
    with FilterStorage(tmp_path / "history.db") as storage:
        save_history(storage)
        result = read_local_history(storage, friendly(ADDRESS), now=NOW)
        assert result.status == "available"
        assert result.analysis.count == 3
        assert result.analysis.min_price_nano == 7*TON
        assert result.analysis.median_price_nano == 9*TON
        assert result.max_price_nano == 11*TON
        assert result.analysis.latest_at == NOW-600
        assert result.markets == ("неизвестен",)
        assert "не завершена" in result.checkpoint_note
        assert read_local_history(storage, "0:"+"cd"*32, now=NOW).status == "empty"
        assert read_local_history(storage, ADDRESS, now=NOW+31*86400).status == "empty"
        assert read_local_history(storage, ADDRESS, now=NOW-6000).status == "empty"


@pytest.mark.parametrize("address,status", [(None, "no_address"), ("bad", "invalid_address"),
                                             (ADDRESS, "no_storage")])
def test_missing_inputs_are_distinguished(address, status):
    assert read_local_history(None, address, now=NOW).status == status


def test_local_history_failure_does_not_crash():
    with FilterStorage(":memory:") as storage:
        storage.close()
        assert read_local_history(storage, ADDRESS, now=NOW).status == "unavailable"


def test_scanner_keeps_above_budget_reference_across_pages_and_one_timestamp(tmp_path):
    subject = replace(lot(marketplace="PORTALS"), address=ADDRESS)
    other = lot("other", 10*TON, number=102, marketplace="MRKT")
    source = scanner_source([subject, other])
    def pages(filters):
        source.search_calls.append(filters)
        return SearchResult([subject] if filters.page == 1 else [other], 2, filters.page, 2)
    source.search_lots = pages
    clocks = []
    def now():
        clocks.append(1)
        return WHEN
    with FilterStorage(tmp_path / "scan.db") as storage:
        save_history(storage)
        scanner = ScannerService(source, storage, now_provider=now, image_fetcher=lambda _: None)
        result = scanner.run_scan(ScanOptions("Xmas Stocking", markets=("PORTALS", "MRKT"), max_price_nano=8*TON))
        assert len(result.hits) == 1
        hit = result.hits[0]
        assert hit.comparison.alternative.external_id == "other"
        assert hit.history.analysis.count == 3 and hit.observed_at == NOW
        assert hit.scope_viewed == 2 and len(result.observed_lots) == 2
        assert hit.comparison.discount_percent == 20
        assert clocks == [1]
        assert len(source.search_calls) == 2 and source.get_lot_calls == []


def test_requested_curated_monochrome_without_pair_precedes_discounted_fallback(tmp_path):
    from tests.fakes import make_lot
    curated = make_lot(marketplace="PORTALS", external_id="curated", model="Common",
                       backdrop="Bright", price_nano=9*TON, number=124571)
    fallback = make_lot(marketplace="PORTALS", external_id="fallback", model="RareRed",
                        backdrop="Onyx", price_nano=5*TON, number=777)
    pair = replace(fallback, external_id="pair", price_nano=10*TON, number=888)
    source = scanner_source([curated, fallback, pair])
    with FilterStorage(tmp_path / "mono.db") as storage:
        storage.upsert_monochrome_combo("Xmas Stocking", "Common", "Bright", post_id=1)
        scanner = ScannerService(source, storage, monochrome_catalog=storage, image_fetcher=lambda _: None)
        result = scanner.run_scan(ScanOptions("Xmas Stocking", require_monochrome=True))
        assert result.hits[0].lot.external_id == "curated"
        assert result.hits[0].comparison is None
        assert any(h.comparison is not None for h in result.hits[1:])
        assert result.hits[0].score < max(h.score for h in result.hits[1:])


def test_no_storage_retains_findings_without_history():
    source = scanner_source([lot(marketplace="PORTALS")])
    result = ScannerService(source, image_fetcher=lambda _: None).run_scan(
        ScanOptions("Xmas Stocking", max_price_nano=9*TON))
    assert len(result.hits) == 1 and result.hits[0].history.status == "no_address"
