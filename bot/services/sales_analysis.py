"""Conservative exact-NFT observations; no listing price becomes a sale.

Optional net values are replays of specific observed events with complete,
event-bound actual expense evidence. They are not projected resale returns.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from bot.sources.models import CompletedSale
from bot.sources.ton_address import normalize_ton_address


@dataclass(frozen=True)
class ConfirmedCosts:
    source: str
    trace_id: str
    action_id: str
    nft_address: str
    sale_price_nano: int
    sale_at: int
    entry_price_nano: int
    seller_fee_nano: Optional[int]
    buyer_cost_nano: Optional[int]
    evidence: str


@dataclass(frozen=True)
class SalesAnalysis:
    count: int
    earliest_at: Optional[int] = None
    latest_at: Optional[int] = None
    min_price_nano: Optional[int] = None
    median_price_nano: Optional[Decimal] = None
    net_min_nano: Optional[int] = None
    net_median_nano: Optional[Decimal] = None


def _median(values: list[int]) -> Decimal:
    values = sorted(values)
    mid = len(values) // 2
    return Decimal(values[mid]) if len(values) % 2 else (Decimal(values[mid-1]) + values[mid]) / 2


def analyze_sales(
    sales: tuple[CompletedSale, ...], nft_address: str, *,
    entry_price_nano: Optional[int] = None,
    costs: Optional[tuple[ConfirmedCosts, ...]] = None, now: Optional[int] = None,
) -> SalesAnalysis:
    now = int(time.time()) if now is None else now
    address = normalize_ton_address(nft_address)
    # Dedup even for callers other than the database reader.
    eligible = {(s.source, s.trace_id, s.action_id): s for s in sales
                if address is not None and normalize_ton_address(s.nft_address) == address
                and type(s.occurred_at) is int and now-30*86400 <= s.occurred_at <= now
                and type(s.price_nano) is int and s.price_nano > 0}
    if not eligible:
        return SalesAnalysis(0)
    values = [s.price_nano for s in eligible.values()]
    times = [s.occurred_at for s in eligible.values()]
    net = []
    if (len(eligible) >= 3 and type(entry_price_nano) is int and entry_price_nano > 0
            and costs is not None):
        evidence = {(c.source, c.trace_id, c.action_id): c for c in costs}
        for key, sale in eligible.items():
            cost = evidence.get(key)
            if (cost is None or cost.nft_address != address
                    or type(cost.sale_price_nano) is not int or cost.sale_price_nano != sale.price_nano
                    or type(cost.sale_at) is not int or cost.sale_at != sale.occurred_at
                    or type(cost.entry_price_nano) is not int or cost.entry_price_nano != entry_price_nano
                    or type(cost.seller_fee_nano) is not int or cost.seller_fee_nano < 0
                    or type(cost.buyer_cost_nano) is not int or cost.buyer_cost_nano < 0
                    or not isinstance(cost.evidence, str) or not cost.evidence.strip()):
                net = []
                break
            net.append(sale.price_nano - cost.seller_fee_nano - entry_price_nano - cost.buyer_cost_nano)
    return SalesAnalysis(
        len(eligible), min(times), max(times), min(values), _median(values),
        min(net) if net else None, _median(net) if net else None,
    )
