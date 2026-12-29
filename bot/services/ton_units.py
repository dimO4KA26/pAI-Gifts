"""Перевод цен между TON и нанотонами БЕЗ дробных чисел (float запрещён).

1 TON = 1 000 000 000 нанотонов. Человек пишет «до=10.5» (в TON), а фильтры
поиска принимают целые нанотоны. Разбор строго строковый: сначала проверка
формата регулярным выражением, потом целочисленная арифметика. Никаких float
и Decimal на этом пути — точность полная на любом значении.

Форматирование обратно (нанотоны -> строка TON) тоже целочисленное: деление
с остатком (divmod), а не деление с плавающей точкой.
"""

from __future__ import annotations

import re

from bot.services.errors import SearchCommandError
from bot.sources.models import TON_NANOTONS as NANO_PER_TON

# Целая часть — до 10 цифр, дробная — от 0 до 9 цифр (нанотоны).
# Точка или запятая в качестве десятичного разделителя; ведущий плюс,
# минус, буквы и экспонента запрещены.
_TON_PATTERN = re.compile(r"^\d{1,10}(?:[.,]\d{1,9})?$")
_NANO_DIGITS = 9


def ton_to_nanotons(text: str) -> int:
    """Перевести строку в TON («10», «10.5», «10,5») в целые нанотоны.

    Ошибка формата — SearchCommandError с понятным текстом, никогда не float.
    """
    cleaned = text.strip().replace(" ", "")
    if not cleaned or not _TON_PATTERN.fullmatch(cleaned):
        raise SearchCommandError(
            f"цена «{text.strip()}» не похожа на число в TON. "
            "Пример: до=10 или до=10.5 (можно с запятой: до=10,5)"
        )
    cleaned = cleaned.replace(",", ".")
    if "." in cleaned:
        whole_text, frac_text = cleaned.split(".", 1)
        # Дробная часть дополняется нулями справа до 9 знаков: 10.5 -> 500000000.
        nano = int(whole_text) * NANO_PER_TON + int(frac_text.ljust(_NANO_DIGITS, "0"))
    else:
        nano = int(cleaned) * NANO_PER_TON
    return nano


def format_ton(nano: int) -> str:
    """Формат целых нанотонов строкой в TON («7650000000» -> «7.65») без float."""
    if nano < 0:
        raise ValueError("цена в нанотонах не может быть отрицательной")
    whole, frac = divmod(int(nano), NANO_PER_TON)
    if frac == 0:
        return str(whole)
    # Хвостовые нули дробной части убираем, значащие нули внутри не трогаем:
    # 1 -> «0.000000001», 8_139_600_000 -> «8.1396».
    frac_text = f"{frac:09d}".rstrip("0")
    return f"{whole}.{frac_text}"
