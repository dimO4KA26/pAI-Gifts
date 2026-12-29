"""Проверки Telegram-слоя (задача 4) без настоящего Telegram и сети.

aiogram используется только для сборки роутера; обработчик вызывается
напрямую с сообщением-двойником (StubMessage), ответ копится в него.
"""

import asyncio

from aiogram import Router

from bot.services.access import AccessPolicy
from bot.services.message_router import MessageRouter
from bot.telegram.handlers import build_router, handle_message
from fakes import FakeGiftSource, StubMessage


def make_service() -> MessageRouter:
    return MessageRouter(
        access=AccessPolicy("424242"),
        gift_service=FakeGiftSource(),  # type: ignore[arg-type]
    )


class TestHandlers:
    def test_build_router_returns_router(self):
        router = build_router(make_service())
        assert isinstance(router, Router)

    def test_handler_sends_service_reply(self):
        message = StubMessage("/help", user_id=424242)
        asyncio.run(handle_message(message, make_service()))
        assert len(message.replies) == 1
        assert "/search Xmas Stocking" in message.replies[0]

    def test_handler_start(self):
        message = StubMessage("/start", user_id=424242)
        asyncio.run(handle_message(message, make_service()))
        assert message.replies and "приватный бот поиска подарков" in message.replies[0]

    def test_handler_non_text_message(self):
        # Фото/стикер: text=None — логика отвечает подсказкой, ничего не падает.
        message = StubMessage(None, user_id=424242)
        asyncio.run(handle_message(message, make_service()))
        assert message.replies and "текстовые команды" in message.replies[0]

    def test_handler_denies_foreign(self):
        message = StubMessage("/start", user_id=999)
        asyncio.run(handle_message(message, make_service()))
        assert message.replies and "только у его владельца" in message.replies[0]

    def test_handler_setup_mode_shows_id(self):
        service = MessageRouter(
            access=AccessPolicy(""),
            gift_service=FakeGiftSource(),  # type: ignore[arg-type]
        )
        message = StubMessage("/start", user_id=555000)
        asyncio.run(handle_message(message, service))
        assert message.replies and "555000" in message.replies[0]

    def test_handler_ignores_message_without_from_user(self):
        # Системное сообщение без автора: не отвечаем, не падаем.
        class NoAuthorMessage(StubMessage):
            def __init__(self):
                super().__init__("/start", user_id=424242)
                self.from_user = None

        message = NoAuthorMessage()
        asyncio.run(handle_message(message, make_service()))
        assert message.replies == []

    def test_router_messages_registered(self):
        # У роутера зарегистрирован один обработчик всех входящих сообщений.
        router = build_router(make_service())
        assert len(router.message.handlers) == 1
