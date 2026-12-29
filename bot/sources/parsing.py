"""Помощники разбора ответов площадки в общие модели.

Здесь живёт самое важное требование к целостности данных: цены разбираются
СТРОГО в целые нанотоны (int). Любая дробь, пустота или мусор в цене —
понятная ошибка источника, а не молчаливое превращение в 0 или float.
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional

from .exceptions import SourceParseError
from .models import Attribute

# Целое неотрицательное число: только цифры, без знака, точки и экспоненты.
_NANO_RE = re.compile(r"^\d+$")


def parse_nanotons_strict(value: Any) -> int:
    """Разобрать цену в целые нанотоны (int).

    Поддерживаются:
      - уже целое неотрицательное int (пропускается как есть);
      - строка из цифр, возможно с подчёркиваниями-разделителями ("7650000000",
        "7_650_000_000") -> int.

    Всё остальное — ошибка формата с понятным текстом:
      - дробное число (float или "7.65") — цена должна быть целым нанотонами;
      - пустая строка, мусор ("12abc"), неподдерживаемый тип.

    Никаких float на выходе и никакого изобретения значений.
    """
    if isinstance(value, bool):
        raise SourceParseError(f"цена не может быть логическим значением: {value!r}")
    if isinstance(value, int):
        if value < 0:
            raise SourceParseError(
                f"цена не может быть отрицательной (нанотоны >= 0): {value!r}"
            )
        return value
    if isinstance(value, str):
        text = value.strip().replace("_", "")
        if text == "":
            raise SourceParseError("пустая строка цены (ожидались целые нанотоны)")
        if not _NANO_RE.match(text):
            raise SourceParseError(
                f"некорректный формат цены, ожидались целые нанотоны: {value!r}"
            )
        return int(text)
    if isinstance(value, float):
        raise SourceParseError(
            f"цена пришла дробным числом, а должна быть целым нанотонами: {value!r}"
        )
    raise SourceParseError(f"неподдерживаемый тип цены: {type(value).__name__}")


def parse_rarity_per_mille(value: Any) -> Optional[int]:
    """Разобрать rarity_per_mille (редкость в тысячных) в int | None.

    Отсутствующее значение -> None. Число (целое или целая float) -> int.
    Нецелая дробь или мусор -> понятная ошибка.
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise SourceParseError(f"rarity_per_mille не может быть логическим: {value!r}")
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value.is_integer():
            return int(value)
        raise SourceParseError(f"rarity_per_mille должен быть целым числом: {value!r}")
    if isinstance(value, str):
        text = value.strip().replace("_", "")
        if text == "":
            return None
        if _NANO_RE.match(text):
            return int(text)
        raise SourceParseError(f"некорректный rarity_per_mille: {value!r}")
    raise SourceParseError(
        f"неподдерживаемый тип rarity_per_mille: {type(value).__name__}"
    )


def as_text(value: Any) -> Optional[str]:
    """Извлечь текст из поля, которое может быть строкой, числом или объектом {name: ...}.

    Возвращает None, если значения нет или оно не приводимо к короткому тексту.
    """
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        return text or None
    if isinstance(value, dict):
        return as_text(value.get("name"))
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def parse_int_lenient(value: Any) -> Optional[int]:
    """Мягко разобрать целое число из int/целой float/строки цифр.

    Для необязательных полей (number, count, page, pages): при неудаче — None,
    без исключений (это не критичный сбой формата).
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    if isinstance(value, str):
        text = value.strip().replace("_", "")
        if _NANO_RE.match(text):
            return int(text)
    return None


def parse_float_lenient(value: Any) -> Optional[float]:
    """Мягко разобрать число (необязательное поле, например rarity_score)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        text = value.strip().replace("_", "")
        try:
            return float(text)
        except ValueError:
            return None
    return None


def parse_attribute(value: Any) -> Optional[Attribute]:
    """Разобрать атрибут (model/backdrop/symbol) в Attribute | None.

    Принимает объект {name, rarity_per_mille}. Если пришла только строка с
    именем — вернёт Attribute с этим именем и None-редкостью. Пустое -> None.
    """
    if value is None:
        return None
    if not isinstance(value, dict):
        name = as_text(value)
        if name is None:
            return None
        return Attribute(name=name)
    name = as_text(value.get("name"))
    if name is None:
        return None
    rarity = parse_rarity_per_mille(value.get("rarity_per_mille"))
    return Attribute(name=name, rarity_per_mille=rarity)


def decode_json(raw: bytes, url: str) -> Any:
    """Разобрать тело ответа как JSON или бросить SourceParseError."""
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SourceParseError(f"ответ не в кодировке UTF-8: {url} — {exc}") from exc
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        snippet = text.strip()[:200]
        raise SourceParseError(
            f"ответ не является JSON: {url} — {exc}; начало ответа: {snippet!r}"
        ) from exc
