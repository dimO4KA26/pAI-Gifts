"""Best-effort read of exact-NFT history already stored locally; no network."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from bot.services.sales_analysis import SalesAnalysis, analyze_sales
from bot.sources.ton_address import normalize_ton_address


@dataclass(frozen=True)
class LocalHistory:
    status: str
    analysis: SalesAnalysis = SalesAnalysis(0)
    max_price_nano: Optional[int] = None
    markets: tuple[str, ...] = ()
    checkpoint_note: str = "Свежесть локального сбора неизвестна."


def read_local_history(storage, address: Optional[str], *, now: int) -> LocalHistory:
    if not address:
        return LocalHistory("no_address")
    normalized = normalize_ton_address(address)
    if normalized is None:
        return LocalHistory("invalid_address")
    if storage is None:
        return LocalHistory("no_storage")
    try:
        sales = storage.list_sales(normalized, now=now)
        analysis = analyze_sales(sales, normalized, now=now)
        checkpoint_note = "Свежесть локального сбора неизвестна."
        try:
            checkpoint = storage.get_sales_checkpoint("toncenter")
            if checkpoint is not None:
                state = "диапазон прочитан" if checkpoint.complete else "пагинация не завершена"
                updated = (datetime.fromtimestamp(checkpoint.updated_at, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
                           if checkpoint.updated_at else "ещё не получена")
                checkpoint_note = f"Локальный сбор: {state}; последняя страница: {updated}."
        except Exception:
            pass  # History observations may still be usable without checkpoint.
        if not analysis.count:
            return LocalHistory("empty", checkpoint_note=checkpoint_note)
        return LocalHistory("available", analysis, max(s.price_nano for s in sales),
                            tuple(sorted({s.marketplace or "неизвестен" for s in sales})),
                            checkpoint_note)
    except Exception:
        return LocalHistory("unavailable")
