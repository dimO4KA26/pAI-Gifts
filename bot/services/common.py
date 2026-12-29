"""Общие помощники сервисов: тексты ошибок, тип «сейчас» и внутренняя ошибка.

Без Telegram и без сети — только тексты и мелкие функции, общие для
GiftService (/search, /models) и DealService (/deal), чтобы не дублировать
их в двух модулях.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Callable

from bot.sources.exceptions import (
    SourceError,
    SourceHTTPError,
    SourceNetworkError,
    SourceParseError,
)

# Текущее время в UTC по умолчанию. В тестах подменяется фиксированным.
NowProvider = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


INTERNAL_ERROR_TEXT = (
    "⚠️ Внутренняя ошибка при выполнении команды. Подробности в журнале бота. "
    "Попробуйте позже."
)


def source_error_text(error: SourceError) -> str:
    """Понятный текст для каждой ошибки источника (без traceback)."""
    if isinstance(error, SourceNetworkError):
        return (
            "🌐 Не удалось связаться с Thermos (сбой сети или таймаут после "
            "повторов). Попробуйте позже."
        )
    if isinstance(error, SourceHTTPError):
        return (
            f"🌐 Thermos вернул ошибку HTTP {error.status}. Попробуйте позже; "
            "если повторится, сообщите владельцу бота."
        )
    if isinstance(error, SourceParseError):
        return (
            "🌐 Thermos прислал ответ в неожиданном формате. Попробуйте позже; "
            "если повторится, сообщите владельцу бота."
        )
    return "🌐 Источник данных Thermos сейчас недоступен. Попробуйте позже."
