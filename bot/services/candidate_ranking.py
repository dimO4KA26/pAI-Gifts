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
    # Resolve whole identity components first: a later row can bridge an
    # address-only copy to a numbered copy already seen at a lower price.
    copies = (lot, *sample)
    parents = list(range(len(copies)))

    def root(index):
        while parents[index] != index:
            parents[index] = parents[parents[index]]
            index = parents[index]
        return index

    owners: dict[tuple, int] = {}
    for index, copy in enumerate(copies):
        for alias in _aliases(copy):
            previous = owners.setdefault(alias, index)
            parents[root(index)] = root(previous)

    # Cheapest integer-priced representative wins BEFORE checking positivity
    # or attributes. A zero/negative cheapest copy cannot revive a dearer one.
    seen: set[int] = set()
    own = root(0)
    matches = []
    for index in sorted((i for i in range(1, len(copies)) if type(copies[i].price_nano) is int),
                        key=lambda i: (copies[i].price_nano, normalize_name(copies[i].marketplace),
                                       copies[i].external_id)):
        group = root(index)
        if group == own or group in seen:
            continue
        seen.add(group)
        other = copies[index]
        if other.price_nano <= 0:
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
