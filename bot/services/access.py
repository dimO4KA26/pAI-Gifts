"""Проверка доступа: бот отвечает только владельцу (OWNER_ID из .env).

Правила задачи 4:

— OWNER_ID пуст (или не число) → режим настройки: на /start бот отвечает
  числовым ID пишущего и короткой инструкцией, куда его вписать; остальные
  команды закрыты;
— OWNER_ID задан → разрешено только владельцу; всем остальным — краткий
  отказ без утечки данных (ни примеров, ни названий, ни настроек);
— OWNER_ID задан, но это не число → считаем незаданным (режим настройки);
  main.py при запуске печатает об этом предупреждение в консоль.

Токены никогда не запрашиваются в чате и не хардкодятся — только .env.
"""

from __future__ import annotations

from enum import Enum, auto
from typing import Optional


class AccessDecision(Enum):
    """Решение о доступе для одного входящего сообщения."""

    ALLOWED = auto()  # владелец, бот настроен — команды работают
    SETUP_MODE = auto()  # бот не настроен: только /start с подсказкой
    DENIED = auto()  # чужой пользователь при настроенном боте


def parse_owner_id(text: Optional[str]) -> Optional[int]:
    """Разобрать OWNER_ID из .env: число → int, пусто/мусор → None.

    None всегда означает «владелец не настроен» — и для пустой строки,
    и для случайного текста. Telegram ID — положительное целое число,
    поэтому 0 и отрицательные значения (а также мусор) считаем незаданными.
    """
    if text is None:
        return None
    cleaned = text.strip()
    # Разрешаем только обычные ASCII-цифры. Юникодный isdigit() принимает
    # «²» и другие знаки, для которых int() может бросить ValueError;
    # не-ASCII цифры по правилам настройки также не считаем OWNER_ID.
    if not cleaned.isascii() or not cleaned.isdigit():
        return None
    try:
        value = int(cleaned)
    except ValueError:
        # Слишком длинная строка также может не пройти ограничение int().
        return None
    if value <= 0:
        return None
    return value


class AccessPolicy:
    """Кто может пользоваться ботом. Только логика, без Telegram."""

    def __init__(self, owner_id_text: Optional[str]) -> None:
        self._owner_id = parse_owner_id(owner_id_text)

    @property
    def owner_id(self) -> Optional[int]:
        """ID владельца или None, если бот не настроен."""
        return self._owner_id

    @property
    def configured(self) -> bool:
        return self._owner_id is not None

    def decide(self, user_id: int) -> AccessDecision:
        if self._owner_id is None:
            return AccessDecision.SETUP_MODE
        if user_id == self._owner_id:
            return AccessDecision.ALLOWED
        return AccessDecision.DENIED
