"""Разбор команды /search в параметры поиска (чистая логика, без Telegram).

Формат (пример из задачи 4):

    /search Xmas Stocking; модель=НАЗВАНИЕ; фон=НАЗВАНИЕ; символ=НАЗВАНИЕ;
    номер=123; до=10; маркет=MRKT

Первое слово после /search — коллекция, она обязательна. Всё остальное
необязательно: пары «ключ=значение» через точку с запятой, в любом порядке,
регистр ключей не важен. Понимаются ключи по-русски (модель, фон, символ,
номер, до, от, маркет) и их английские синонимы (model, backdrop, symbol,
number, max, min, market).

«до» и «от» задаются в TON и переводятся в целые нанотоны без float
(см. bot/services/ton_units.py). Если задано только «до», нижняя граница
принимается за 0 (API Thermos требует обе границы цены сразу).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from bot.services.errors import SearchCommandError
from bot.services.ton_units import ton_to_nanotons

# Маркеты (площадки), известные по docs/API_THERMOS.md. Список используется
# ТОЛЬКО для мягкой подсказки: неизвестное имя не ошибка — передаётся в поиск
# как есть, чтобы не отсекать новые площадки.
KNOWN_MARKETS: tuple[str, ...] = (
    "MRKT",
    "TONNEL",
    "GETGEMS",
    "PORTALS",
    "THERMOS",
    "THERMOS_ONCHAIN",
)
_KNOWN_MARKETS_FOLDED = {name.casefold() for name in KNOWN_MARKETS}

# Ключи пар «ключ=значение»: как написал человек -> каноничное имя.
_KEYS = {
    "модель": "model",
    "model": "model",
    "фон": "backdrop",
    "backdrop": "backdrop",
    "символ": "symbol",
    "symbol": "symbol",
    "номер": "number",
    "number": "number",
    "до": "max",
    "max": "max",
    "от": "min",
    "min": "min",
    "маркет": "market",
    "market": "market",
}
_ALLOWED_KEYS_TEXT = "модель, фон, символ, номер, до, от, маркет"

# Номер подарка: целое без минуса, до 9 цифр достаточно.
_NUMBER_PATTERN = re.compile(r"^\d{1,9}$")


@dataclass(frozen=True)
class ParsedSearchCommand:
    """Результат разбора /search — простые данные без Telegram и без сети.

    prices в целых нанотонах (int); ``notes`` — необязательные примечания
    (например, про неизвестный маркет), которые показываются человеку.
    """

    collection: str
    model: Optional[str] = None
    backdrop: Optional[str] = None
    symbol: Optional[str] = None
    number: Optional[int] = None
    markets: tuple[str, ...] = ()
    price_min_nano: Optional[int] = None
    price_max_nano: Optional[int] = None
    notes: tuple[str, ...] = field(default_factory=tuple)


def _clean_name(value: str) -> str:
    """Убрать лишние пробелы по краям и внутри («Xmas   Stocking» -> «Xmas Stocking»)."""
    return re.sub(r"\s+", " ", value.strip())


def parse_search_command(args: Optional[str]) -> ParsedSearchCommand:
    """Разобрать аргументы команды /search.

    Всё, что не так — SearchCommandError с понятным текстом и примером.
    """
    text = (args or "").strip()
    parts = [_clean_name(part) for part in text.split(";")]
    collection = parts[0] if parts else ""
    if not collection:
        raise SearchCommandError(
            "не указана коллекция. Пример: /search Xmas Stocking "
            "или /search Xmas Stocking; модель=Snow; до=10"
        )

    model: Optional[str] = None
    backdrop: Optional[str] = None
    symbol: Optional[str] = None
    number: Optional[int] = None
    markets: list[str] = []
    price_min_nano: Optional[int] = None
    price_max_nano: Optional[int] = None
    notes: list[str] = []

    for part in parts[1:]:
        if not part:
            continue  # лишние точки с запятой подряд — не ошибка
        if "=" not in part:
            raise SearchCommandError(
                f"не понял часть «{part}»: каждая часть после коллекции должна быть "
                f"вида ключ=значение. Ключи: {_ALLOWED_KEYS_TEXT}. "
                "Пример: /search Xmas Stocking; модель=Snow; до=10"
            )
        key_raw, value_raw = part.split("=", 1)
        key = key_raw.strip().casefold()
        value = _clean_name(value_raw)
        canonical = _KEYS.get(key)
        if canonical is None:
            raise SearchCommandError(
                f"неизвестный ключ «{key_raw.strip()}». Разрешены: {_ALLOWED_KEYS_TEXT}. "
                "Пример: /search Xmas Stocking; модель=Snow; до=10"
            )
        if not value:
            raise SearchCommandError(
                f"у ключа «{key_raw.strip()}» пустое значение. "
                "Пример: /search Xmas Stocking; модель=Snow"
            )
        if canonical in ("model", "backdrop", "symbol"):
            if canonical == "model":
                model = value
            elif canonical == "backdrop":
                backdrop = value
            else:
                symbol = value
        elif canonical == "number":
            if not _NUMBER_PATTERN.fullmatch(value):
                raise SearchCommandError(
                    f"«номер» должен быть целым числом без минуса, получено «{value}». "
                    "Пример: номер=123"
                )
            number = int(value)
        elif canonical == "max":
            price_max_nano = ton_to_nanotons(value)
        elif canonical == "min":
            price_min_nano = ton_to_nanotons(value)
        else:  # market
            markets.extend(m.strip() for m in value.split(",") if m.strip())

    if price_min_nano is not None and price_max_nano is None:
        raise SearchCommandError(
            "задан «от=», но не задан «до=»: Thermos требует обе границы цены сразу. "
            "Пример: /search Xmas Stocking; от=1; до=10"
        )
    if price_max_nano is not None and price_min_nano is None:
        # «до» без «от»: нижняя граница 0 — по условию задачи.
        price_min_nano = 0
    if (
        price_min_nano is not None
        and price_max_nano is not None
        and price_min_nano > price_max_nano
    ):
        raise SearchCommandError(
            "нижняя граница цены больше верхней (от=... больше до=...). "
            "Пример правильный: от=1; до=10"
        )

    unknown_markets = [
        name for name in markets if name.casefold() not in _KNOWN_MARKETS_FOLDED
    ]
    if unknown_markets:
        notes.append(
            "ℹ️ Маркет "
            + ", ".join(f"«{name}»" for name in unknown_markets)
            + " не входит в известный список ("
            + ", ".join(KNOWN_MARKETS)
            + ") — передаю в поиск как есть."
        )

    return ParsedSearchCommand(
        collection=collection,
        model=model,
        backdrop=backdrop,
        symbol=symbol,
        number=number,
        markets=tuple(markets),
        price_min_nano=price_min_nano,
        price_max_nano=price_max_nano,
        notes=tuple(notes),
    )
