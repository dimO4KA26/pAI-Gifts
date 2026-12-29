"""Подсказки похожих названий при опечатках (модуль difflib стандартной библиотеки).

Когда человек в /search или /models пишет несуществующую коллекцию, модель,
фон или символ, логика берёт список названий из кэша источника
(list_collections / get_collection_attributes) и предлагает ближайшие варианты.
"""

from __future__ import annotations

import difflib
from typing import Optional, Sequence


def suggest_similar(
    value: str,
    candidates: Sequence[str],
    *,
    limit: int = 3,
    cutoff: float = 0.6,
) -> list[str]:
    """Вернуть до ``limit`` названий, похожих на ``value``.

    Сравнение без учёта регистра (casefold), а возвращаются оригинальные
    названия — как они лежат в справочнике источника. Совпадение «сам с собой»
    исключается: функция вызывается только когда точного совпадения не нашлось.
    """
    if not value or not candidates:
        return []
    folded: dict[str, str] = {}
    for candidate in candidates:
        folded.setdefault(candidate.casefold(), candidate)
    query = value.strip().casefold()
    folded.pop(query, None)  # точное совпадение — не «похожее», defensive.
    matches = difflib.get_close_matches(query, list(folded), n=limit, cutoff=cutoff)
    return [folded[match] for match in matches]
