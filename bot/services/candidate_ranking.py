"""Explainable listing comparisons; never sale values or predicted profit."""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

from bot.services.lot_selection import gift_key, normalize_name
from bot.sources.models import Lot
from bot.sources.ton_address import normalize_ton_address


@dataclass(frozen=True)
class ListingComparison:
    alternative: Lot
    level: str
    count: int
    discount_percent: Decimal


def _aliases(lot: Lot) -> set[tuple]:
    keys = {gift_key(lot), ("listing", normalize_name(lot.marketplace), lot.external_id)}
    address = normalize_ton_address(lot.address) if lot.address else None
    if address is not None:
        keys.add(("address", address))
    return keys


def _attribute(lot: Lot, name: str) -> Optional[str]:
    value = getattr(lot, name)
    return normalize_name(value.name) or None if value is not None else None


def compare_listing(lot: Lot, sample: tuple[Lot, ...]) -> Optional[ListingComparison]:
    if type(lot.price_nano) is not int or lot.price_nano <= 0:
        return None
    model, backdrop = _attribute(lot, "model"), _attribute(lot, "backdrop")
    if not model or not backdrop:
        return None
    # Cheapest copy wins BEFORE attribute matching; never borrow missing
    # attributes from another listing or resurrect a more expensive copy.
    seen: set[tuple] = set()
    own = _aliases(lot)
    matches = []
    for other in sorted((s for s in sample if type(s.price_nano) is int and s.price_nano > 0),
                        key=lambda s: (s.price_nano, normalize_name(s.marketplace), s.external_id)):
        aliases = _aliases(other)
        duplicate = bool(aliases & seen)
        seen.update(aliases)
        if duplicate or aliases & own:
            continue
        if (normalize_name(other.collection) == normalize_name(lot.collection)
                and _attribute(other, "model") == model
                and _attribute(other, "backdrop") == backdrop):
            matches.append(other)
    symbol = _attribute(lot, "symbol")
    exact = [s for s in matches if symbol and _attribute(s, "symbol") == symbol]
    selected = exact or matches
    if not selected:
        return None
    alternative = selected[0]
    gap = Decimal(alternative.price_nano - lot.price_nano) * 100 / alternative.price_nano
    return ListingComparison(alternative, "exact" if exact else "model_backdrop", len(selected), gap)


def candidate_sort_key(hit) -> tuple:
    comparison = getattr(hit, "comparison", None)
    gap = max(Decimal(0), comparison.discount_percent) if comparison else Decimal(0)
    return (-getattr(hit, "requested_priority", 0), -hit.score, -gap,
            hit.lot.price_nano, normalize_name(hit.lot.collection),
            normalize_name(hit.lot.marketplace), hit.lot.external_id)
