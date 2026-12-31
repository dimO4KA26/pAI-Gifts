"""Приём и отправка сообщений (aiogram). Логики здесь нет — только мост.

Слой умеет ровно два действия: взять из входящего сообщения текст и ID автора
и отправить в чат готовый ответ, который вернула логика (bot/services): текст
и, для /search и /deal, Inline-кнопки под ним (задача 6). Ни разбора команд,
ни поиска, ни форматирования здесь нет — выбор URL остаётся в bot/services.
"""

from __future__ import annotations

import asyncio
from typing import Optional, Protocol

from aiogram import Router
from aiogram.types import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
    WebAppInfo,
)

from bot.services.links import Reply


class MessageService(Protocol):
    """Договор с логикой: текст сообщения и ID автора -> готовый ответ (текст + кнопки)."""

    def handle_message_reply(self, text: Optional[str], user_id: int) -> Reply: ...


def _build_reply_markup(reply: Reply) -> Optional[InlineKeyboardMarkup]:
    """Превратить кнопки-данные в InlineKeyboardMarkup (по одной кнопке на строку).

    Возвращает None, если кнопок нет — тогда сообщение отправляется без
    клавиатуры. Выбор URL и текста кнопок делает логика (bot/services).
    """
    rows = [
        [InlineKeyboardButton(text=button.text, url=button.url)]
        for button in reply.buttons
    ]
    if reply.web_app_url:
        # Кнопка Mini App — только когда логика явно её выдала (владельцу, https).
        rows.append(
            [
                InlineKeyboardButton(
                    text="Открыть Mini App",
                    web_app=WebAppInfo(url=reply.web_app_url),
                )
            ]
        )
    if not rows:
        return None
    return InlineKeyboardMarkup(inline_keyboard=rows)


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
    reply = await asyncio.to_thread(
        service.handle_message_reply, message.text, user_id
    )
    markup = _build_reply_markup(reply)
    try:
        if markup is None:
            sent = await message.answer(reply.text)
        else:
            sent = await message.answer(reply.text, reply_markup=markup)
        # Некоторые двойники и обёртки могут сигнализировать об ошибке False.
        if sent is False:
            return
        # Доставка подтверждена: теперь можно зафиксировать показанные лоты.
        deliver = getattr(reply, "deliver", None)
        if deliver is not None:
            deliver()
    finally:
        # Освобождаем временные владения и при False, и при исключении
        # answer(): недоставленный лот должен остаться доступен повторно.
        finish = getattr(reply, "finish", None)
        if finish is not None:
            finish()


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
