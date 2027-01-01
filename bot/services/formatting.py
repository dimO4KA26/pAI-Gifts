"""Форматирование ответов бота: выдача поиска, модели коллекции, лимит Telegram.

Отвечает простым текстом (без Markdown), чтобы названия коллекций не ломали
отправку. Всё, что длиннее лимита Telegram (4096 символов), безопасно
обрезается. Цены печатаются целочисленным форматированием из нанотонов
(без float) — см. bot/services/ton_units.py.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional

from bot.services.ton_units import format_ton
from bot.sources.models import CollectionAttributes, Lot, SearchResult

# Сколько самых дешёвых лотов показываем в /search (и сколько запрашиваем).
SEARCH_LIMIT = 10

TELEGRAM_MAX_LENGTH = 4096


def utf16_length(text: str) -> int:
    """Telegram counts UTF-16 units, not Python codepoints."""
    return len(text.encode("utf-16-le", errors="replace")) // 2


def clip_utf16(text: str, limit: int) -> str:
    if utf16_length(text) <= limit:
        return text
    if limit <= 0:
        return ""
    return text.encode("utf-16-le", errors="replace")[:2*(limit-1)].decode("utf-16-le", errors="ignore") + "…"


_TRUNCATION_SUFFIX = "\n\n… (ответ обрезан под лимит Telegram)"

# Обязательная оговорка в КАЖДОМ ответе /deal (задача 5). Без неё ответ
# не отправляем: разница — между ценами выставления, а не прибыль.
DEAL_DISCLAIMER = (
    "Разница между ценами выставления, до вычета комиссий. "
    "История продаж не учтена, выгода не гарантирована"
)

_CACHE_NOTE = (
    "ℹ️ Цены взяты из кэша поиска Thermos: это цены ВЫСТАВЛЕНИЯ лотов, "
    "а не продаж; свежесть кэша не гарантирована."
)

EMPTY_RESULT_TEXT = (
    "Ничего не найдено: в кэше поиска Thermos нет лотов по этим условиям.\n"
    "Попробуйте ослабить фильтры — убрать номер, фон, символ или маркет — "
    "или поднять границу «до»."
)


def truncate_for_telegram(text: str, limit: int = TELEGRAM_MAX_LENGTH) -> str:
    """Безопасно обрезать текст под лимит Telegram (4096 символов)."""
    if len(text) <= limit:
        return text
    cut = limit - len(_TRUNCATION_SUFFIX)
    if cut <= 0:
        return text[:limit]
    return text[:cut] + _TRUNCATION_SUFFIX


def with_deal_disclaimer(text: str, limit: int = TELEGRAM_MAX_LENGTH) -> str:
    """Добавить обязательную оговорку /deal так, чтобы она выжила при обрезке.

    Обычный truncate_for_telegram обрезает хвост, а оговорка должна остаться
    в КАЖДОМ ответе /deal, поэтому сначала оставляем место под неё.
    """
    full = text + "\n\n" + DEAL_DISCLAIMER
    if len(full) <= limit:
        return full
    body_limit = limit - len(_TRUNCATION_SUFFIX) - 2 - len(DEAL_DISCLAIMER)
    if body_limit <= 0:
        # Крайний случай (оговорка сама не влезает) — обычная обрезка.
        return truncate_for_telegram(full, limit)
    return text[:body_limit] + _TRUNCATION_SUFFIX + "\n\n" + DEAL_DISCLAIMER


def parse_unlock_date(value: Optional[str]) -> Optional[datetime]:
    """Разобрать дату разблокировки (unlock_date) источника.

    Неизвестный формат — None (ничего не выдумываем и не показываем).
    Наивное время (без пояса) считаем UTC — так источник и отдаёт.
    """
    if not value:
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def format_search_result(result: SearchResult, *, now: datetime) -> str:
    """Готовый текст ответа на /search.

    ``now`` — текущий момент (timezone-aware) для пометки unlock_date в
    будущем; в тестах подставляется фиксированное время.
    """
    items = list(result.items)[:SEARCH_LIMIT]
    if not items:
        return EMPTY_RESULT_TEXT

    lines: list[str] = [
        f"🔍 Найдено лотов: {result.count}. Показываю до {SEARCH_LIMIT} "
        "самых дешёвых:",
        _CACHE_NOTE,
    ]
    for index, lot in enumerate(items, start=1):
        head = f"{index}. {lot.collection}"
        if lot.number is not None:
            head += f" #{lot.number}"
        head += f" — {format_ton(lot.price_nano)} TON ({lot.marketplace})"
        lines.append(head)

        attrs: list[str] = []
        if lot.model is not None:
            attrs.append(f"модель: {lot.model.name}")
        if lot.backdrop is not None:
            attrs.append(f"фон: {lot.backdrop.name}")
        if lot.symbol is not None:
            attrs.append(f"символ: {lot.symbol.name}")
        if attrs:
            lines.append("   " + " · ".join(attrs))

        unlock = parse_unlock_date(lot.unlock_date)
        if unlock is not None and unlock > now:
            lines.append(
                f"   🔒 разблокируется {unlock.strftime('%Y-%m-%d %H:%M UTC')} "
                "— сейчас заблокирован"
            )

    return truncate_for_telegram("\n".join(lines))


def format_models(attributes: CollectionAttributes) -> str:
    """Готовый текст ответа на /models: список моделей коллекции."""
    models = attributes.models
    if not models:
        return (
            f"В справочнике Thermos у коллекции «{attributes.name}» нет моделей "
            "(список пуст). Проверьте название коллекции."
        )
    lines = [f"🧩 Модели коллекции «{attributes.name}» ({len(models)}):"]
    for index, model in enumerate(models, start=1):
        if model.rarity_per_mille is None:
            lines.append(f"{index}. {model.name}")
        else:
            lines.append(f"{index}. {model.name} — редкость {model.rarity_per_mille}/1000")
    example = models[0].name
    lines.append(
        f"Подсказка: используйте названия в /search, например: "
        f"/search {attributes.name}; модель={example}"
    )
    return truncate_for_telegram("\n".join(lines))


# -- /deal ----------------------------------------------------------------------

def _lot_title(lot: Lot) -> str:
    """Короткий заголовок лота: коллекция и, если есть, номер."""
    title = lot.collection
    if lot.number is not None:
        title += f" #{lot.number}"
    return title


def _lot_attributes(lot: Lot) -> str:
    """Строка атрибутов лота (модель/фон/символ), что реально пришли от источника."""
    attrs: list[str] = []
    attrs.append(f"модель: {lot.model.name if lot.model is not None else 'неизвестна'}")
    if lot.backdrop is not None:
        attrs.append(f"фон: {lot.backdrop.name}")
    if lot.symbol is not None:
        attrs.append(f"символ: {lot.symbol.name}")
    return " · ".join(attrs) if attrs else "атрибуты не указаны"


def format_deal_result(
    *,
    subject: Lot,
    next_lot: Optional[Lot],
    difference_percent: Optional[str],
    buy_order_text: str,
    notes: tuple[str, ...] = (),
) -> str:
    """Готовый текст ответа на /deal (без оговорки — её добавляет сервис).

    subject — самый дешёвый лот; next_lot — следующий похожий (None, если
    сравнивать не с чем); difference_percent — готовая строка разницы
    (None, если посчитать не удалось); buy_order_text — строка заявки.
    """
    lines: list[str] = []
    if notes:
        lines.extend(notes)
        lines.append("")

    lines.append(
        f"💼 Самый дешёвый лот: {_lot_title(subject)} — "
        f"{format_ton(subject.price_nano)} TON ({subject.marketplace})"
    )
    lines.append(f"   {_lot_attributes(subject)}")
    lines.append("")

    if next_lot is None:
        if subject.model is None:
            lines.append(
                "сравнить не с чем: модель основного лота неизвестна, "
                "поэтому пару с другой неизвестной моделью нельзя подтвердить."
            )
        else:
            lines.append(
                "сравнить не с чем: это единственный подходящий лот — других "
                "лотов с той же моделью не найдено."
            )
    else:
        lines.append(
            f"Следующий похожий лот: {_lot_title(next_lot)} — "
            f"{format_ton(next_lot.price_nano)} TON ({next_lot.marketplace})"
        )
        lines.append(f"   {_lot_attributes(next_lot)}")
        if difference_percent is None:
            lines.append("Разница: не удалось посчитать.")
        elif difference_percent == "0":
            lines.append("Разница: 0% — цены равны.")
        else:
            lines.append(f"Разница: {difference_percent}% — следующий лот дороже.")

    lines.append("")
    lines.append(buy_order_text)
    return "\n".join(lines)
