"""Comparison of actual listing samples, not projected sale prices."""
from dataclasses import replace
from decimal import Decimal
from itertools import permutations
from types import SimpleNamespace

import pytest

from bot.services.candidate_ranking import compare_listing, candidate_sort_key
from bot.sources.models import Attribute
from tests.fakes import make_lot

TON = 1_000_000_000
ADDRESS = "0:" + "ab" * 32


def lot(id="subject", price=8*TON, **kwargs):
    return make_lot(external_id=id, price_nano=price, model="Snow", backdrop="Onyx",
                    symbol=kwargs.pop("symbol", "Moon"), number=kwargs.pop("number", 101), **kwargs)


def test_exact_level_wins_even_when_fallback_is_cheaper():
    subject = lot()
    exact = lot("exact", 10*TON, number=102, marketplace="MRKT")
    fallback = lot("other-symbol", 9*TON, symbol="Sun", number=103)
    result = compare_listing(subject, (subject, exact, fallback))
    assert result.level == "exact"
    assert result.alternative.external_id == "exact"
    assert result.alternative.marketplace == "MRKT"
    assert result.discount_percent == Decimal("20")
    assert result.count == 1


@pytest.mark.parametrize("symbol", [None, "Sun", "  "])
def test_missing_or_different_symbol_uses_model_backdrop(symbol):
    result = compare_listing(lot(), (lot("pair", 10*TON, number=102, symbol=symbol),))
    assert result.level == "model_backdrop" and result.discount_percent == 20


@pytest.mark.parametrize("field", ["model", "backdrop", "collection"])
def test_unknown_or_different_required_attribute_is_not_comparable(field):
    subject = lot()
    pair = lot("pair", 10*TON, number=102)
    values = (None, Attribute("  "), Attribute("Other")) if field != "collection" else ("Other",)
    for value in values:
        assert compare_listing(subject, (replace(pair, **{field: value}),)) is None
    if field != "collection":
        assert compare_listing(replace(subject, **{field: None}), (pair,)) is None


def test_names_are_normalized_but_not_guessed():
    pair = replace(lot("pair", 10*TON, number=102), model=Attribute("  sNOW "),
                   backdrop=Attribute("ONYX"), symbol=Attribute(" moon "), collection=" xmas  stocking ")
    assert compare_listing(lot(), (pair,)).level == "exact"


def test_own_gift_address_and_listing_copies_are_excluded():
    subject = replace(lot(), address=ADDRESS)
    copies = (lot("same-number", 12*TON),
              replace(lot("same-nft", 13*TON, number=None), address=ADDRESS),
              replace(subject, price_nano=14*TON, number=999))
    assert compare_listing(subject, copies) is None


def test_dedup_uses_cheapest_copy_before_symbol_matching_counts_unique_gifts():
    sample = (lot("incomplete", 9*TON, symbol=None, number=102),
              lot("expensive-copy", 12*TON, number=102, marketplace="MRKT"),
              lot("other", 10*TON, number=103, symbol="Sun"),
              lot("other-copy", 11*TON, number=103, symbol="Sun"))
    result = compare_listing(lot(), sample)
    assert result.level == "model_backdrop" and result.count == 2
    assert result.alternative.external_id == "incomplete"
    assert result.alternative.price_nano == 9*TON


def test_transitive_aliases_exclude_whole_own_nft_without_subject_in_sample():
    subject = replace(lot(number=None), address=ADDRESS)
    copy = lot("copy", 9*TON, number=102)
    bridge = replace(lot("bridge", 10*TON, number=102), address=ADDRESS)
    for sample in permutations((copy, bridge)):
        assert compare_listing(subject, sample) is None


def test_transitive_aliases_never_resurrect_expensive_complete_copy():
    cheapest = lot("incomplete", 9*TON, number=102, symbol=None)
    complete = replace(lot("complete", 10*TON, number=103), address=ADDRESS)
    bridge = replace(lot("bridge", 11*TON, number=102), address=ADDRESS)
    for sample in permutations((cheapest, complete, bridge)):
        result = compare_listing(lot(), sample)
        assert result.level == "model_backdrop"
        assert result.alternative.external_id == "incomplete"
        assert result.count == 1


def test_transitive_aliases_count_one_unique_other_nft():
    cheapest = lot("cheapest", 9*TON, number=102)
    copy = replace(lot("copy", 10*TON, number=103), address=ADDRESS)
    bridge = replace(lot("bridge", 11*TON, number=102), address=ADDRESS)
    for sample in permutations((cheapest, copy, bridge)):
        result = compare_listing(lot(), sample)
        assert result.count == 1
        assert result.alternative.external_id == "cheapest"


@pytest.mark.parametrize("price", [0, -1])
def test_nonpositive_cheapest_copy_blocks_expensive_duplicate(price):
    cheapest = lot("nonpositive", price, number=102, symbol=None)
    expensive = lot("expensive", 10*TON, number=102)
    for sample in permutations((cheapest, expensive)):
        assert compare_listing(lot(), sample) is None


@pytest.mark.parametrize("price,expected", [(10*TON, "0"), (12*TON, "-20"), (8*TON, "20")])
def test_signed_gap_uses_alternative_denominator(price, expected):
    result = compare_listing(lot(price=price), (lot("pair", 10*TON, number=102),))
    assert result.discount_percent == Decimal(expected)


@pytest.mark.parametrize("bad", [0, -1, True, 1.5])
def test_invalid_price_cannot_be_a_comparison(bad):
    assert compare_listing(lot(price=bad), (lot("pair", 10*TON, number=102),)) is None
    assert compare_listing(lot(), (lot("pair", bad, number=102),)) is None


def hit(id, score, *, comparison=None, requested_priority=0):
    return SimpleNamespace(lot=lot(id), score=score, comparison=comparison,
                           requested_priority=requested_priority)


def test_score_and_requested_features_precede_discount_but_gap_breaks_ties():
    gap = compare_listing(lot(), (lot("pair", 10*TON, number=102),))
    hits = [hit("gap", 25, comparison=gap), hit("unique-nice", 40),
            hit("no-pair", 25), hit("curated", 20, requested_priority=3)]
    assert [h.lot.external_id for h in sorted(hits, key=candidate_sort_key)] == [
        "curated", "unique-nice", "gap", "no-pair"]


def test_sub_cent_gap_not_rounded_before_sort_and_ties_deterministic():
    pair = lot("pair", 10*TON, number=102)
    a = hit("a", 10, comparison=compare_listing(lot(price=8*TON), (pair,)))
    z = hit("z", 10, comparison=compare_listing(lot(price=8*TON-1), (pair,)))
    assert sorted([a, z], key=candidate_sort_key)[0].lot.external_id == "z"
    assert [h.lot.external_id for h in sorted([hit("z", 1), hit("a", 1)], key=candidate_sort_key)] == ["a", "z"]
