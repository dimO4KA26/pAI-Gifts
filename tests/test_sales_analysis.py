from dataclasses import replace

import pytest

from bot.sources.models import CompletedSale

ADDRESS = "0:" + "ab" * 32
NOW = 1700000000


def observations():
    return tuple(CompletedSale("toncenter", "t", str(i), ADDRESS,
                               price, NOW-100+i)
                 for i, price in enumerate((10_000_000_000, 12_000_000_000, 20_000_000_000)))


def test_exact_address_recent_history_only_and_no_assumed_net():
    from bot.services.sales_analysis import analyze_sales

    sales = observations()
    other = replace(sales[0], nft_address="0:" + "cd"*32)
    old = replace(sales[0], action_id="old", occurred_at=NOW-30*86400-1)
    future = replace(sales[0], action_id="future", occurred_at=NOW+1)
    result = analyze_sales((*sales, sales[0], other, old, future), ADDRESS, now=NOW)
    assert result.count == 3
    assert result.min_price_nano == 10_000_000_000
    assert result.median_price_nano == 12_000_000_000
    assert result.latest_at == NOW-98
    assert result.net_min_nano is None
    assert result.net_median_nano is None
    assert analyze_sales(sales, "0:" + "ef"*32, now=NOW).count == 0


def costs_for(sales):
    from bot.services.sales_analysis import ConfirmedCosts

    return tuple(ConfirmedCosts(
        source=s.source, trace_id=s.trace_id, action_id=s.action_id,
        nft_address=s.nft_address, sale_price_nano=s.price_nano,
        sale_at=s.occurred_at, entry_price_nano=8_000_000_000,
        seller_fee_nano=1_000_000_000, buyer_cost_nano=500_000_000,
        evidence="test-only actual expense receipt",
    ) for s in sales)


def test_exact_event_expense_replay_uses_all_costs_without_floats():
    from bot.services.sales_analysis import analyze_sales

    sales = observations()
    result = analyze_sales(sales, ADDRESS, now=NOW,
                           entry_price_nano=8_000_000_000, costs=costs_for(sales))
    assert result.net_min_nano == 500_000_000
    assert result.net_median_nano == 2_500_000_000


@pytest.mark.parametrize("change", [
    {"seller_fee_nano": None}, {"buyer_cost_nano": None},
    {"seller_fee_nano": -1}, {"buyer_cost_nano": True}, {"evidence": ""},
    {"nft_address": "0:" + "cd"*32}, {"sale_price_nano": 1},
    {"sale_at": NOW-200}, {"entry_price_nano": 9_000_000_000},
    {"source": "another-source"},
])
def test_incomplete_or_inapplicable_expenses_suppress_all_net(change):
    from bot.services.sales_analysis import analyze_sales

    sales = observations()
    costs = costs_for(sales)
    costs = (replace(costs[0], **change), *costs[1:])
    result = analyze_sales(sales, ADDRESS, now=NOW, entry_price_nano=8_000_000_000,
                           costs=costs)
    assert result.net_min_nano is None


def test_insufficient_sales_and_missing_receipts_are_not_zero_costs():
    from bot.services.sales_analysis import analyze_sales

    sales = observations()
    assert analyze_sales(sales[:2], ADDRESS, now=NOW, entry_price_nano=8_000_000_000,
                         costs=costs_for(sales[:2])).net_min_nano is None
    assert analyze_sales(sales, ADDRESS, now=NOW, entry_price_nano=8_000_000_000,
                         costs=costs_for(sales[:2])).net_min_nano is None
    zeros = tuple(replace(c, seller_fee_nano=0, buyer_cost_nano=0)
                  for c in costs_for(sales))
    assert analyze_sales(sales, ADDRESS, now=NOW, entry_price_nano=8_000_000_000,
                         costs=zeros).net_min_nano == 2_000_000_000
