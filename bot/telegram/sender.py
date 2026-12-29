"""Тонкий асинхронный отправитель уведомлений владельцу (только send_message)."""

from __future__ import annotations

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramRetryAfter
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from bot.services.links import Button

logger = logging.getLogger(__name__)


class TelegramNotificationSender:
    def __init__(self, bot: Bot, owner_id: int, loop: asyncio.AbstractEventLoop, max_retries: int = 2) -> None:
        self._bot = bot
        self._owner_id = owner_id
        self._loop = loop
        self._max_retries = max_retries

    def send(self, text: str, buttons: tuple[Button, ...]) -> bool:
        try:
            future = asyncio.run_coroutine_threadsafe(self._send(text, buttons), self._loop)
            return future.result()
        except Exception:
            logger.exception("не удалось отправить уведомление владельцу")
            return False

    async def _send(self, text: str, buttons: tuple[Button, ...]) -> bool:
        markup = None
        if buttons:
            markup = InlineKeyboardMarkup(
                inline_keyboard=[[InlineKeyboardButton(text=b.text, url=b.url)] for b in buttons]
            )
        retries = 0
        while True:
            try:
                await self._bot.send_message(self._owner_id, text, reply_markup=markup)
                return True
            except TelegramRetryAfter as exc:
                if retries >= self._max_retries:
                    logger.error("TelegramRetryAfter: повторы исчерпаны")
                    return False
                retries += 1
                wait_seconds = min(max(0.0, float(exc.retry_after)), 300.0)
                await asyncio.sleep(wait_seconds)
