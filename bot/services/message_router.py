"""Маршрутизация сообщений: что ответить на входящий текст (без Telegram).

Принимает от Telegram-слоя «сырые» простые данные — текст сообщения и ID его
автора — и возвращает ГОТОВЫЙ текст ответа. Здесь живёт решение о доступе
(владелец/чужой/режим настройки) и выбор команды; сама обработка /search и
/models — в GiftService. Каждое исходящее сообщение проходит через
ограничение длины Telegram (4096 символов).
"""

from __future__ import annotations

from typing import Optional

from bot.services.access import AccessDecision, AccessPolicy
from bot.services.formatting import truncate_for_telegram
from bot.services.gift_service import GiftService
from bot.services.texts import (
    DENIAL_TEXT,
    HELP_TEXT,
    SETUP_HINT_TEXT,
    SETUP_START_TEXT,
    START_TEXT,
    UNKNOWN_COMMAND_TEXT,
    UNKNOWN_MESSAGE_TEXT,
)


def split_command(text: Optional[str]) -> tuple[Optional[str], str]:
    """Разделить текст на (имя команды, аргументы).

    «/search abc» -> ("search", "abc");
    «/search@MyBot abc» -> ("search", "abc") — форма с @username бота;
    не команда (обычный текст) -> (None, текст как есть).
    Регистр команды не важен.
    """
    stripped = (text or "").strip()
    if not stripped.startswith("/"):
        return None, stripped
    head, _, tail = stripped.partition(" ")
    command = head[1:].split("@", 1)[0].strip().casefold()
    return (command or None), tail.strip()


class MessageRouter:
    """Решает, что ответить. Telegram-слой только передаёт и отправляет."""

    def __init__(self, access: AccessPolicy, gift_service: GiftService) -> None:
        self._access = access
        self._gift = gift_service

    def handle_message(self, text: Optional[str], user_id: int) -> str:
        """Готовый ответ на сообщение. Никогда не бросает исключений наружу.

        Правила доступа (задача 4): чужому — краткий отказ без данных; в режиме
        настройки — только /start с числовым ID и инструкцией, остальные
        команды закрыты.
        """
        decision = self._access.decide(user_id)
        if decision is AccessDecision.DENIED:
            return DENIAL_TEXT
        if decision is AccessDecision.SETUP_MODE:
            command, _ = split_command(text)
            if command == "start":
                return SETUP_START_TEXT.format(user_id=user_id)
            return SETUP_HINT_TEXT

        command, args = split_command(text)
        if command is None:
            return UNKNOWN_MESSAGE_TEXT
        if command == "start":
            return truncate_for_telegram(START_TEXT)
        if command == "help":
            return truncate_for_telegram(HELP_TEXT)
        if command == "search":
            return truncate_for_telegram(self._gift.search(args))
        if command == "deal":
            return truncate_for_telegram(self._gift.deal(args))
        if command == "models":
            return truncate_for_telegram(self._gift.models(args))
        return UNKNOWN_COMMAND_TEXT
