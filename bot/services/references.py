"""Разрешение названий коллекций и атрибутов по справочникам источника.

Общая логика для /search, /models и /deal: совпадение без учёта регистра,
при опечатке — похожие названия (difflib), при отсутствии похожих — примеры
из справочника. Без Telegram и без сети: работает только через общий
интерфейс ``GiftSource``.
"""

from __future__ import annotations

from typing import Optional

from bot.services.suggest import suggest_similar
from bot.sources.base import GiftSource

_SUGGEST_LIMIT = 3


def resolve_collection(
    source: GiftSource,
    raw_name: str,
    *,
    limit: int = _SUGGEST_LIMIT,
    command_hint: str = "/search",
) -> tuple[Optional[str], Optional[str]]:
    """Сопоставить имя коллекции со справочником list_collections (кэш источника).

    Совпадение без учёта регистра; при опечатке — похожие названия (difflib).
    command_hint — команда, которую пример в тексте ошибки подразумевает.
    Возвращает (каноничное имя, None) либо (None, готовый текст ошибки).
    """
    collections = source.list_collections()
    names = [item.name for item in collections]
    folded = {name.casefold(): name for name in names}
    canonical = folded.get(raw_name.casefold())
    if canonical is not None:
        return canonical, None

    suggestions = suggest_similar(raw_name, names, limit=limit)
    if suggestions:
        listed = "\n".join(f"• {name}" for name in suggestions)
        return None, (
            f"⚠️ Коллекция «{raw_name}» не найдена.\n"
            f"Возможно, вы имели в виду:\n{listed}\n"
            "\n"
            "Проверьте название и попробуйте ещё раз. "
            f"Пример: {command_hint} Xmas Stocking"
        )
    examples = ", ".join(names[:5]) if names else "список коллекций пуст"
    return None, (
        f"⚠️ Коллекция «{raw_name}» не найдена, похожих названий тоже нет.\n"
        f"Примеры коллекций: {examples}.\n"
        "Проверьте название и попробуйте ещё раз."
    )


def resolve_attribute(
    source: GiftSource,
    collection: str,
    kind_label: str,
    kind_verb: str,
    list_name: str,
    raw_value: str,
    *,
    limit: int = _SUGGEST_LIMIT,
) -> tuple[Optional[str], Optional[str]]:
    """Сопоставить модель/фон/символ со справочником get_collection_attributes.

    list_name — имя списка в справочнике (models/backdrops/symbols).
    Возвращает (каноничное имя, None) либо (None, готовый текст ошибки).
    """
    attributes = source.get_collection_attributes(collection)
    names: list[str] = [attr.name for attr in getattr(attributes, list_name)]
    folded = {name.casefold(): name for name in names}
    canonical = folded.get(raw_value.casefold())
    if canonical is not None:
        return canonical, None

    suggestions = suggest_similar(raw_value, names, limit=limit)
    if suggestions:
        listed = "\n".join(f"• {name}" for name in suggestions)
        return None, (
            f"⚠️ {kind_label.capitalize()} «{raw_value}» {kind_verb} "
            f"в коллекции «{collection}».\n"
            f"Возможно, вы имели в виду:\n{listed}\n"
            "\n"
            "Проверьте название и попробуйте ещё раз."
        )
    if not names:
        return None, (
            f"⚠️ {kind_label.capitalize()} «{raw_value}» {kind_verb}: справочник "
            f"коллекции «{collection}» не содержит ни одного названия "
            "(список пуст). Проверьте название."
        )
    examples = ", ".join(names[:5])
    return None, (
        f"⚠️ {kind_label.capitalize()} «{raw_value}» {kind_verb} в коллекции "
        f"«{collection}», похожих названий тоже нет.\n"
        f"Примеры: {examples}."
    )
