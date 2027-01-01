"""Bounded, shared scan facts/signals/unknowns; no network or profit estimate."""
from datetime import datetime, timezone
from decimal import Decimal

from bot.services.formatting import clip_utf16
from bot.services.ton_units import format_ton


def label(value, limit=80):
    return clip_utf16(" ".join(str(value).split()), limit)


def _price(value):
    if value is None:
        return "неизвестен"
    text = format_ton(value)
    return text if len(text) <= 40 else "слишком большое значение"


def _utc(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def _percent(value):
    # Source prices are unbounded integers. Cap only the displayed magnitude,
    # before quantize can overflow Decimal precision or grow the message.
    if value > Decimal("1000000"):
        return ">1000000"
    if 0 < value < Decimal("0.01"):
        return "<0.01"
    return format(value.quantize(Decimal("0.01")), "f").rstrip("0").rstrip(".")


def comparison_text(hit):
    comparison = hit.comparison
    if comparison is None:
        return "Нет данных: сопоставимой пары в выборке нет (нужны известные модель+фон)."
    alternative = comparison.alternative
    prices = (f"{_price(hit.lot.price_nano)} TON на {label(hit.lot.marketplace, 40)} против "
              f"{_price(alternative.price_nano)} TON на {label(alternative.marketplace, 40)}")
    gap = comparison.discount_percent
    if gap > 0:
        line = f"на {_percent(gap)}% дешевле альтернативы ({prices}); маржа неизвестна."
    elif gap < 0:
        line = f"на {_percent(-gap)}% дороже альтернативы ({prices}); маржа неизвестна."
    else:
        line = f"цены равны ({prices}); маржа неизвестна."
    basis = ("точное совпадение по атрибутам, номер может отличаться"
             if comparison.level == "exact" else
             "сравнение по модель+фон, символ отличается или неизвестен; номер может отличаться")
    number = f"#{label(alternative.number, 28)}" if alternative.number is not None else "номер неизвестен"
    reference = f"Альтернатива: {number}; ID: {label(alternative.external_id, 80)}."
    return f"{line}\n{basis}; альтернатив: {comparison.count}.\n{reference}"


def history_text(hit):
    history = hit.history
    messages = {
        "no_address": "нет адреса NFT",
        "invalid_address": "невалидный mainnet-адрес NFT",
        "no_storage": "локальное хранилище не подключено",
        "unavailable": "ошибка чтения локальной истории",
        "empty": "нет покупок в сохранённой выборке; это не означает отсутствия продаж",
    }
    if history is None or history.status != "available":
        reason = messages.get(history.status if history else "no_storage", "свежесть неизвестна")
        checkpoint = history.checkpoint_note if history else "Свежесть локального сбора неизвестна."
        return "История: нет данных — " + reason + ". " + label(checkpoint, 200)
    analysis = history.analysis
    age = f"{max(0, hit.observed_at-analysis.latest_at)} с" if hit.observed_at else "неизвестен"
    return (f"TON Center v3, локальная история только этого NFT: {analysis.count} покупок; "
            f"{_price(analysis.min_price_nano)}–{_price(history.max_price_nano)} TON; "
            f"медиана {_price(analysis.median_price_nano)} TON.\n"
            f"Первая: {_utc(analysis.earliest_at)}; последняя: {_utc(analysis.latest_at)}; "
            f"возраст на момент снимка: {age}.\n"
            f"Рынок продаж: {label(', '.join(history.markets), 80)}. "
            f"{label(history.checkpoint_note, 200)}\n"
            "Не все маркеты/off-chain сделки; полнота неизвестна. Не доказательство спроса на модель.")


def candidate_block(hit):
    lot, assessment = hit.lot, hit.assessment
    number = f" #{label(lot.number, 28)}" if lot.number is not None else ""
    model = label(lot.model.name if lot.model else "неизвестна", 80)
    backdrop = label(lot.backdrop.name if lot.backdrop else "не указан", 80)
    symbol = label(lot.symbol.name if lot.symbol else "не указан", 80)
    lines = [
        f"Подарок: {label(lot.collection)}{number} — кандидат, маржа неизвестна",
        "Наблюдаемые факты (Thermos, цены объявлений):",
        f"Модель: {model}; Фон: {backdrop}; Символ: {symbol}",
        f"Цена: {_price(lot.price_nano)} TON; Маркет: {label(lot.marketplace, 40)}",
        f"Floor модели: {_price(assessment.model_floor_nano)}; floor фона: {_price(assessment.backdrop_floor_nano)} TON",
        comparison_text(hit),
        f"альтернатива искалась только в охвате до 100 лотов; просмотрено {hit.scope_viewed}, "
        f"уникальных {hit.scope_unique}; " + ("лимит страниц достигнут." if hit.scope_capped else "в пределах загруженной выборки."),
        history_text(hit),
        "Сигналы интереса: " + label("; ".join(hit.reasons) or "нет дополнительных признаков", 300),
    ]
    # Keep provenance explicit even when a huge reason was shortened above.
    if assessment.curated_monochrome:
        lines.append("монохром: @gifts_monochrome (ручная подборка)")
    elif assessment.monochrome:
        lines.append("монохром: цвет иконки (приближённо)")
    elif assessment.monochrome_fallback:
        lines.append("монохром-кандидат: тёмный/нейтральный фон; цвет модели не проверен")
    lines.append("Нет данных: комиссии и расходы не подтверждены — маржа неизвестна.")
    lines.append(f"Снимок: {_utc(hit.observed_at) if hit.observed_at else 'дата неизвестна'}; свежесть кэша Thermos неизвестна.")
    return "\n".join(lines)
