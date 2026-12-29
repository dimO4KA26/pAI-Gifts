"""Приём и отправка сообщений (aiogram). Логики здесь нет — только мост.

Слой умеет ровно два действия: взять из входящего сообщения текст и ID автора
и отправить в чат готовый текст ответа, который вернула логика
(bot/services). Ни разбора команд, ни поиска, ни форматирования здесь нет.
"""

from __future__ import annotations

import asyncio
from typing import Optional, Protocol

from aiogram import Router
from aiogram.types import Message


class MessageService(Protocol):
    """Договор с логикой: текст сообщения и ID автора -> готовый ответ."""

    def handle_message(self, text: Optional[str], user_id: int) -> str: ...


async def handle_message(message: Message, service: MessageService) -> None:
    """Обработать одно входящее сообщение: спросить логику и отправить её ответ.

    Логика синхронная (внутри блокирующие запросы к API), поэтому вызывается
    в отдельном потоке через asyncio.to_thread — polling не замирает.
    """
    from_user = message.from_user
    if from_user is None:
        # Служебное/системное сообщение без автора: отвечать некому и нечего
        # проверять по доступу — просто игнорируем его.
        return
    user_id = from_user.id
    reply = await asyncio.to_thread(service.handle_message, message.text, user_id)
    await message.answer(reply)


def build_router(service: MessageService) -> Router:
    """Собрать aiogram-роутер: один обработчик принимает ВСЕ сообщения.

    Отдельные фильтры команд не нужны: команду из текста выделяет логика
    (bot/services/message_router.py), слой Telegram остаётся тонким.
    """
    router = Router(name="pai-gifts")

    @router.message()
    async def _on_any_message(message: Message) -> None:
        await handle_message(message, service)

    return router
