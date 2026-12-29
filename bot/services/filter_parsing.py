"""Разбор команды /add в условия фильтра (чистая логика, без Telegram).

Формат — та же простая логика «ключ=значение через точку с запятой», что
у /search (см. bot/services/search_parsing.py):

    /add Xmas Stocking; модель=Snow; фон=Red; до=10.5; разница=15

Первое слово после /add — коллекция, она обязательна. Остальное
необязательно, порядок любой, регистр ключей не важен. «до» пишется в TON
и переводится в целые нанотоны без float (ton_to_nanotons). «разница» —
минимальная разница в процентах: разбирается строкой в точный Decimal
(без float), по умолчанию 10, допустимый диапазон — больше 0 и не больше 99.

Разрешение названий по справочнику (подсказки при опечатках) здесь НЕ
делается — это работа FilterService, как у /search в GiftService.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Optional

from bot.services.errors import SearchCommandError
from bot.services.ton_units import ton_to_nanotons

# Процент разницы по умолчанию, если «разница=...» не задана.
DEFAULT_MIN_DIFF_PERCENT = Decimal("10")

# Ключи пар «ключ=значение»: как написал человек -> каноничное имя.
_KEYS = {
    "модель": "model",
    "model": "model",
    "фон": "backdrop",
    "backdrop": "backdrop",
    "до": "max",
    "max": "max",
    "разница": "diff",
    "diff": "diff",
    "percent": "diff",
}
_ALLOWED_KEYS_TEXT = "модель, фон, до, разница"

# Процент: целое или дробное число строкой (точка или запятая), без знака,
# без экспоненты и без лишних пробелов внутри. Ведущие нули разрешены.
_PERCENT_PATTERN = re.compile(r"^\d+(?:[.,]\d+)?$")

# Разумный диапазон процента разницы (задача 7).
_MIN_DIFF_PERCENT_EXCLUSIVE = Decimal("0")
_MAX_DIFF_PERCENT = Decimal("99")

_EXAMPLE = "/add Xmas Stocking; модель=Snow; до=10; разница=15"


@dataclass(frozen=True)
class ParsedAddCommand:
    """Результат разбора /add — простые данные без Telegram и без сети.

    max_price_nano — целые нанотоны (int) или None; min_diff_percent —
    точный Decimal (по умолчанию 10).
    """

    collection: str
    model: Optional[str] = None
    backdrop: Optional[str] = None
    max_price_nano: Optional[int] = None
    min_diff_percent: Decimal = DEFAULT_MIN_DIFF_PERCENT


def _clean_name(value: str) -> str:
    """Убрать лишние пробелы по краям и внутри («Xmas   Stocking» -> «Xmas Stocking»)."""
    return re.sub(r"\s+", " ", value.strip())


def parse_percent(value: str) -> Decimal:
    """Разобрать процент разницы строкой точно в Decimal (без float).

    «15» -> Decimal("15"), «12.5»/«12,5» -> Decimal("12.5").
    Всё остальное (мусор, ноль, отрицательное, больше 99) — SearchCommandError
    с понятным текстом.
    """
    cleaned = value.strip()
    if not _PERCENT_PATTERN.fullmatch(cleaned):
        raise SearchCommandError(
            f"«разница» должна быть числом в процентах, получено «{value.strip()}». "
            f"Пример: {_EXAMPLE}"
        )
    try:
        percent = Decimal(cleaned.replace(",", "."))
    except InvalidOperation:
        raise SearchCommandError(
            f"«разница» должна быть числом в процентах, получено «{value.strip()}». "
            f"Пример: {_EXAMPLE}"
        ) from None
    if percent <= _MIN_DIFF_PERCENT_EXCLUSIVE or percent > _MAX_DIFF_PERCENT:
        raise SearchCommandError(
            "«разница» должна быть больше 0 и не больше 99 процентов, "
            f"получено «{value.strip()}». Пример: {_EXAMPLE}"
        )
    return percent


def parse_add_command(args: Optional[str]) -> ParsedAddCommand:
    """Разобрать аргументы команды /add.

    Всё, что не так — SearchCommandError с понятным текстом и примером.
    """
    text = (args or "").strip()
    parts = [_clean_name(part) for part in text.split(";")]
    collection = parts[0] if parts else ""
    if not collection:
        raise SearchCommandError(
            f"не указана коллекция. Пример: {_EXAMPLE}"
        )

    model: Optional[str] = None
    backdrop: Optional[str] = None
    max_price_nano: Optional[int] = None
    min_diff_percent = DEFAULT_MIN_DIFF_PERCENT

    for part in parts[1:]:
        if not part:
            continue  # лишние точки с запятой подряд — не ошибка
        if "=" not in part:
            raise SearchCommandError(
                f"не понял часть «{part}»: каждая часть после коллекции должна быть "
                f"вида ключ=значение. Ключи: {_ALLOWED_KEYS_TEXT}. "
                f"Пример: {_EXAMPLE}"
            )
        key_raw, value_raw = part.split("=", 1)
        key = key_raw.strip().casefold()
        value = _clean_name(value_raw)
        canonical = _KEYS.get(key)
        if canonical is None:
            raise SearchCommandError(
                f"неизвестный ключ «{key_raw.strip()}». Разрешены: {_ALLOWED_KEYS_TEXT}. "
                f"Пример: {_EXAMPLE}"
            )
        if not value:
            raise SearchCommandError(
                f"у ключа «{key_raw.strip()}» пустое значение. Пример: {_EXAMPLE}"
            )
        if canonical == "model":
            model = value
        elif canonical == "backdrop":
            backdrop = value
        elif canonical == "max":
            # TON -> целые нанотоны без float; плохой формат — понятная ошибка там.
            max_price_nano = ton_to_nanotons(value)
        else:  # diff
            min_diff_percent = parse_percent(value)

    return ParsedAddCommand(
        collection=collection,
        model=model,
        backdrop=backdrop,
        max_price_nano=max_price_nano,
        min_diff_percent=min_diff_percent,
    )
