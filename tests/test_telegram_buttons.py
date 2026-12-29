"""Проверки отправки Inline-кнопок в Telegram-слое (задача 6) — без Telegram и сети.

Telegram-слой вызывается с сообщением-двойником (StubMessage), логика —
со службой-двойником или с настоящим MessageRouter на FakeGiftSource.
Проверяем, что кнопки-данные из bot/services превращаются в
InlineKeyboardMarkup и отправляются через reply_markup.
"""

import asyncio

from aiogram.types import InlineKeyboardMarkup

from bot.services.access import AccessPolicy
from bot.services.gift_service import GiftService
from bot.services.links import Button, Reply
from bot.services.message_router import MessageRouter
from bot.telegram.handlers import handle_message
from bot.sources.models import (
    BuyOrderResult,
    Collection,
    SearchResult,
)
from fakes import NOW, FakeGiftSource, StubMessage, make_lot


class StubService:
    """Служба-двойник: всегда возвращает заданный Reply."""

    def __init__(self, reply: Reply) -> None:
        self._reply = reply

    def handle_message_reply(self, text, user_id) -> Reply:
        return self._reply


def flat_buttons(markup: InlineKeyboardMarkup) -> list:
    return [button for row in markup.inline_keyboard for button in row]


def make_router(source: FakeGiftSource) -> MessageRouter:
    return MessageRouter(
        access=AccessPolicy("424242"),
        gift_service=GiftService(source, now_provider=lambda: NOW),  # type: ignore[arg-type]
    )


class TestTelegramLayerButtons:
    def test_attaches_inline_keyboard(self):
        reply = Reply(
            text="ответ",
            buttons=(
                Button(
                    text="Посмотреть подарок: Durov's Cap #3046",
                    url="https://t.me/nft/DurovsCap-3046",
                ),
            ),
        )
        message = StubMessage("/search X", user_id=424242)
        asyncio.run(handle_message(message, StubService(reply)))

        assert message.replies == ["ответ"]
        markup = message.reply_markups[0]
        assert isinstance(markup, InlineKeyboardMarkup)
        buttons = flat_buttons(markup)
        assert len(buttons) == 1
        assert buttons[0].text == "Посмотреть подарок: Durov's Cap #3046"
        assert buttons[0].url == "https://t.me/nft/DurovsCap-3046"

    def test_one_button_per_row(self):
        reply = Reply(
            text="ответ",
            buttons=(
                Button(text="a", url="https://t.me/nft/A-1"),
                Button(text="b", url="https://t.me/nft/B-2"),
            ),
        )
        message = StubMessage("/search X", user_id=424242)
        asyncio.run(handle_message(message, StubService(reply)))
        markup = message.reply_markups[0]
        assert isinstance(markup, InlineKeyboardMarkup)
        # По одной кнопке на строку — чтобы не упираться в лимиты строк.
        assert all(len(row) == 1 for row in markup.inline_keyboard)
        assert len(flat_buttons(markup)) == 2

    def test_no_buttons_no_markup(self):
        reply = Reply(text="ответ", buttons=())
        message = StubMessage("/help", user_id=424242)
        asyncio.run(handle_message(message, StubService(reply)))
        assert message.replies == ["ответ"]
        assert message.reply_markups[0] is None


class TestSearchButtonsEndToEnd:
    def test_search_produces_telegram_gift_button(self):
        source = FakeGiftSource(
            collections=[Collection(name="Xmas Stocking")],
            search_result=SearchResult(
                items=[make_lot(collection="Xmas Stocking", number=5, marketplace="MRKT")],
                count=1,
                page=1,
                pages=1,
            ),
        )
        message = StubMessage("/search Xmas Stocking", user_id=424242)
        asyncio.run(handle_message(message, make_router(source)))

        assert len(message.replies) == 1
        markup = message.reply_markups[0]
        assert isinstance(markup, InlineKeyboardMarkup)
        buttons = flat_buttons(markup)
        assert len(buttons) == 1
        # MRKT формат не подтверждён -> fallback на открытую страницу подарка.
        assert buttons[0].url == "https://t.me/nft/XmasStocking-5"
        assert buttons[0].text.startswith("Посмотреть подарок")

    def test_search_lot_without_number_gives_no_buttons(self):
        source = FakeGiftSource(
            collections=[Collection(name="Xmas Stocking")],
            search_result=SearchResult(
                items=[make_lot(collection="Xmas Stocking", number=None)],
                count=1,
                page=1,
                pages=1,
            ),
        )
        message = StubMessage("/search Xmas Stocking", user_id=424242)
        asyncio.run(handle_message(message, make_router(source)))
        # Нужных данных (номера) нет -> сообщение без клавиатуры.
        assert message.reply_markups[0] is None


class TestDealButtonsEndToEnd:
    def test_deal_produces_buttons_for_subject_and_next(self):
        subject = make_lot(
            collection="Xmas Stocking",
            number=1,
            price_nano=7_650_000_000,
            model="Snow",
            marketplace="MRKT",
        )
        next_lot = make_lot(
            collection="Xmas Stocking",
            number=2,
            price_nano=8_139_600_000,
            model="Snow",
            marketplace="MRKT",
        )
        source = FakeGiftSource(
            collections=[Collection(name="Xmas Stocking")],
            search_result=SearchResult(
                items=[subject, next_lot], count=2, page=1, pages=1
            ),
            buy_order_result=BuyOrderResult(levels=[], top=None),
        )
        message = StubMessage("/deal Xmas Stocking", user_id=424242)
        asyncio.run(handle_message(message, make_router(source)))

        markup = message.reply_markups[0]
        assert isinstance(markup, InlineKeyboardMarkup)
        urls = [button.url for button in flat_buttons(markup)]
        assert "https://t.me/nft/XmasStocking-1" in urls
        assert "https://t.me/nft/XmasStocking-2" in urls

    def test_deal_error_gives_no_buttons(self):
        # Коллекция не найдена -> ошибка, кнопок нет.
        source = FakeGiftSource(collections=[], search_result=SearchResult(items=[], count=0))
        message = StubMessage("/deal НеСуществует", user_id=424242)
        asyncio.run(handle_message(message, make_router(source)))
        assert message.reply_markups[0] is None
